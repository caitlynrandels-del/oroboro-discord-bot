"""DAVE (Discord voice end-to-end encryption) receive fix for py-cord 2.8.x.

The bot takes part in DAVE as a normal member of the call: py-cord already joins the MLS group (it sends
its key package, processes proposals / commits / welcomes and executes transitions), so the bot holds the
same per-sender keys every other member's client holds. What py-cord 2.8.1 gets wrong is the *receive*
order, so every frame was silently dropped. This module patches that path at runtime, following the fixes
that later landed upstream (pycord PR #3159 / #3185, now on master):

  1. transport decrypt (AEAD XChaCha20, "rtpsize"), then strip the RTP header-extension body by its real
     length (2.8.1 always cut 8 bytes) and any RTP padding;
  2. then DAVE-decrypt the Opus frame for the sender (DaveSession.decrypt(user_id, audio, frame)) -- same
     order as @discordjs/voice: transport -> strip extension -> DAVE -> Opus decode;
  3. unencrypted frames during a transition / passthrough window are kept as they are; a frame carrying the
     DAVE marker that can't be decrypted yet is skipped (never fed as garbage to Opus);
  4. when DAVE is not active yet, the transport payload is passed on (2.8.1 left it unset -> dropped);
  5. the post-decode DAVE "decrypt" on PCM is removed, and an Opus error on one frame uses PLC instead of
     killing the receive thread;
  6. RTCP is never E2EE'd: it is no longer pushed through DAVE (that raised on every report).

Logs (logger "oroboro.dave"):
  DAVE receive fix applied (py-cord 2.8.1)
  DAVE session created (protocol v1, channel <id>); key package sent
  DAVE session ready (epoch <n>, protocol v<p>, members <k>, privacy code <code>)
  DAVE first decrypted frame from user <id> (ssrc <s>, <n> bytes, epoch <e>)
  DAVE not active on this call (protocol 0): receiving transport-decrypted audio  (only when it applies)

Set DAVE_FIX=off to skip the patch (stock py-cord behaviour), DAVE_FIX=force to apply on other versions.
Nothing here talks to any outside service.
"""
from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger("oroboro.dave")

DAVE_MAGIC = b"\xfa\xfa"
_PATCHED_VERSIONS = ("2.8.0", "2.8.1")

stats = {"decrypted": 0, "passthrough": 0, "skipped_undecryptable": 0, "skipped_unknown_ssrc": 0,
         "plain_no_dave": 0, "opus_errors": 0, "rtcp_plain": 0}
_state = {"applied": False, "reason": "not applied", "ready_epoch": None, "first": set(), "nodave_logged": False,
          "unknown_logged": set(), "fail_logged": set()}
_lock = threading.Lock()


def strip_extension_and_padding(packet, result: bytes) -> bytes:
    """Remove the (encrypted) RTP header-extension body and RTP padding from a transport-decrypted payload."""
    if getattr(packet, "extended", False):
        try:
            off = int(packet.update_extended_header(result))
        except Exception:
            off = 0
        result = result[off:]
    if getattr(packet, "padding", False) and result:
        pad = result[-1]
        if 0 < pad <= len(result):
            result = result[:-pad]
    return result


def session_info(dave) -> str:
    try:
        members = len(dave.get_user_ids())
    except Exception:
        members = "?"
    code = None
    try:
        code = dave.voice_privacy_code
    except Exception:
        pass
    return (f"epoch {getattr(dave, 'epoch', None)}, protocol v{getattr(dave, 'protocol_version', '?')}, "
            f"members {members}" + (f", privacy code {code}" if code else ""))


def note_ready(dave) -> None:
    """Log 'DAVE session ready' once per epoch."""
    try:
        if not dave.ready:
            return
        ep = dave.epoch
    except Exception:
        return
    with _lock:
        if _state["ready_epoch"] == ep:
            return
        first_time = _state["ready_epoch"] is None
        _state["ready_epoch"] = ep
    if first_time:
        log.info("DAVE session ready (%s)", session_info(dave))
    else:
        log.info("DAVE epoch changed -> %s (%s)", ep, session_info(dave))


def dave_decrypt_frame(dave, uid, ssrc, payload: bytes, media_audio) -> bytes:
    """The DAVE step for one Opus frame. Returns the frame to decode, or b'' to skip it."""
    if dave is None or not getattr(dave, "ready", False):
        if dave is not None and payload[-2:] == DAVE_MAGIC:
            stats["skipped_undecryptable"] += 1   # E2EE frame but our keys are not active yet: never feed ciphertext to Opus
            return b""
        stats["plain_no_dave"] += 1
        return payload
    note_ready(dave)
    is_e2ee = payload[-2:] == DAVE_MAGIC
    if not uid:
        if not is_e2ee:
            stats["passthrough"] += 1
            return payload
        stats["skipped_unknown_ssrc"] += 1
        if ssrc not in _state["unknown_logged"]:
            _state["unknown_logged"].add(ssrc)
            log.info("DAVE: encrypted audio from ssrc %s before its user is known; waiting for the speaking event", ssrc)
        return b""
    try:
        out = dave.decrypt(uid, media_audio, payload)
    except ValueError as e:
        if not is_e2ee:
            stats["passthrough"] += 1   # unencrypted (transition window / silence): keep it
            return payload
        stats["skipped_undecryptable"] += 1
        if uid not in _state["fail_logged"]:
            _state["fail_logged"].add(uid)
            log.info("DAVE: could not decrypt a frame from user %s yet (%s); skipping until keys arrive", uid, e)
        return b""
    stats["decrypted"] += 1 if is_e2ee else 0
    if is_e2ee and uid not in _state["first"]:
        _state["first"].add(uid)
        log.info("DAVE first decrypted frame from user %s (ssrc %s, %d bytes, epoch %s)",
                 uid, ssrc, len(out), getattr(dave, "epoch", None))
    return out


def _install_transition_shim(davey, vstate) -> str:
    """davey >= 0.2: after a commit/welcome is accepted, prepare the transition; on execute, execute it.
    Without this the session shows status=active but ready=False forever (py-cord 2.8.1 never calls them).
    No-op for davey 0.1.x, which activates its keys by itself."""
    DS = getattr(davey, "DaveSession", None)
    if DS is None or not hasattr(DS, "prepare_transition"):
        return ""
    import struct
    from discord.voice import gateway as vgw
    GW, VCS = getattr(vgw, "VoiceWebSocket", None), getattr(vstate, "VoiceConnectionState", None)
    if GW is None or VCS is None:
        return ", transition shim unavailable"
    active = davey.SessionStatus.active
    orig_bin, orig_exec = GW.received_binary_message, VCS.execute_dave_transition

    async def received_binary_message(self, msg):
        op = msg[2] if len(msg) > 2 else None
        session = getattr(self.state, "dave_session", None)
        await orig_bin(self, msg)
        if op in (29, 30) and session is not None and getattr(self.state, "dave_session", None) is session:
            try:
                if session.status == active:  # accepted (a rejected commit makes py-cord reinitialise the session)
                    tid = struct.unpack_from(">H", msg, 3)[0]
                    session.prepare_transition(tid, getattr(self.state, "dave_protocol_version", 0) or session.protocol_version)
                    log.info("DAVE MLS %s processed (transition %s); keys prepared", "commit" if op == 29 else "welcome", tid)
                    note_ready(session)
            except Exception as e:
                log.warning("DAVE prepare_transition failed: %r", e)

    async def execute_dave_transition(self, transition, *a, **k):
        session = getattr(self, "dave_session", None)
        if session is not None:
            try:
                session.execute_transition(transition)
            except Exception as e:
                log.debug("DAVE execute_transition(%s) failed: %r", transition, e)
        r = await orig_exec(self, transition, *a, **k)
        if session is not None:
            note_ready(session)
        return r

    GW.received_binary_message = received_binary_message
    VCS.execute_dave_transition = execute_dave_transition
    return ", davey>=0.2 transition shim on"


def status() -> dict:
    return {"applied": _state["applied"], "reason": _state["reason"], "epoch": _state["ready_epoch"],
            "users_decrypted": len(_state["first"]), **stats}


def apply() -> str:
    """Patch py-cord's voice receive path. Safe to call more than once. Returns a short status string."""
    if _state["applied"]:
        return _state["reason"]
    mode = (os.getenv("DAVE_FIX") or "auto").strip().lower()
    if mode in ("off", "0", "false", "no"):
        _state["reason"] = "disabled by DAVE_FIX=off"
        log.info("DAVE receive fix not applied (%s)", _state["reason"])
        return _state["reason"]
    try:
        import discord
        import davey
        from discord import opus as dopus
        from discord.voice import state as vstate
        from discord.voice.receive import reader as vreader
        from nacl.exceptions import CryptoError
    except Exception as e:
        _state["reason"] = f"voice receive modules unavailable ({type(e).__name__})"
        log.warning("DAVE receive fix not applied (%s)", _state["reason"])
        return _state["reason"]
    ver = getattr(discord, "__version__", "?")
    if ver not in _PATCHED_VERSIONS and mode != "force":
        _state["reason"] = f"py-cord {ver} is not a version this fix targets (set DAVE_FIX=force to apply)"
        log.info("DAVE receive fix not applied (%s)", _state["reason"])
        return _state["reason"]
    PD = getattr(vreader, "PacketDecryptor", None)
    PDec = getattr(dopus, "PacketDecoder", None)
    if PD is None or PDec is None:
        _state["reason"] = "py-cord layout changed (PacketDecryptor/PacketDecoder missing)"
        log.warning("DAVE receive fix not applied (%s)", _state["reason"])
        return _state["reason"]

    audio = davey.MediaType.audio

    def _decrypt_rtp_aead_xchacha20_poly1305_rtpsize(self, packet):
        packet.adjust_rtpsize()
        nonce = packet.nonce + b"\x00" * 20
        try:
            result = self.box.decrypt(bytes(packet.data), bytes(packet.header), nonce)
        except Exception as exc:
            raise CryptoError(exc)
        return strip_extension_and_padding(packet, result)

    def decrypt_rtp(self, packet):
        conn = self.client._connection
        payload = self._decryptor_rtp(packet)
        dave = getattr(conn, "dave_session", None)
        if dave is None and getattr(conn, "dave_protocol_version", 0) == 0 and not _state["nodave_logged"]:
            _state["nodave_logged"] = True
            log.info("DAVE not active on this call (protocol 0): receiving transport-decrypted audio")
        uid = getattr(self.client, "_ssrc_to_id", {}).get(packet.ssrc)
        out = dave_decrypt_frame(dave, uid, packet.ssrc, payload, audio)
        packet.decrypted_data = out
        return out

    def decrypt_rtcp(self, packet):
        stats["rtcp_plain"] += 1
        return self._decryptor_rtcp(packet)  # RTCP is transport-encrypted only, never DAVE

    OpusError = getattr(dopus, "OpusError", Exception)

    def _decode_packet(self, packet):
        assert self._decoder is not None
        if packet:
            try:
                pcm = self._decoder.decode(packet.decrypted_data, fec=False)
            except OpusError:
                stats["opus_errors"] += 1
                pcm = self._decoder.decode(None, fec=False)  # packet-loss concealment for one bad frame
        else:
            nxt = self._buffer.peek_next()
            try:
                if nxt is not None and nxt.decrypted_data:
                    pcm = self._decoder.decode(nxt.decrypted_data, fec=True)
                else:
                    pcm = self._decoder.decode(None, fec=False)
            except OpusError:
                stats["opus_errors"] += 1
                pcm = self._decoder.decode(None, fec=False)
        return packet, pcm

    PD._decrypt_rtp_aead_xchacha20_poly1305_rtpsize = _decrypt_rtp_aead_xchacha20_poly1305_rtpsize
    PD.decrypt_rtp = decrypt_rtp
    PD.decrypt_rtcp = decrypt_rtcp
    PDec._decode_packet = _decode_packet

    # lifecycle logs: session created / ready / epoch, wrapped around py-cord's own handlers
    VCS = getattr(vstate, "VoiceConnectionState", None)
    if VCS is not None:
        orig_reinit = getattr(VCS, "reinit_dave_session", None)
        orig_exec = getattr(VCS, "execute_dave_transition", None)
        if orig_reinit is not None:
            async def reinit_dave_session(self, *a, **k):
                r = await orig_reinit(self, *a, **k)
                if self.dave_session is not None and self.dave_protocol_version > 0:
                    with _lock:
                        _state["ready_epoch"] = None
                    log.info("DAVE session created (protocol v%s, channel %s); key package sent",
                             self.dave_protocol_version, self.channel_id)
                return r
            VCS.reinit_dave_session = reinit_dave_session
        if orig_exec is not None:
            async def execute_dave_transition(self, *a, **k):
                r = await orig_exec(self, *a, **k)
                if self.dave_session is not None:
                    note_ready(self.dave_session)
                return r
            VCS.execute_dave_transition = execute_dave_transition

    # py-cord logs every RTCP SenderReport at INFO as "unexpected"; that was the only thing in the logs.
    class _QuietSR(logging.Filter):
        def filter(self, record):
            if str(record.msg).startswith("Received unexpected rtcp packet") and \
                    "SenderReport" in " ".join(map(str, record.args or ())):
                return False
            return True
    logging.getLogger(vreader.__name__).addFilter(_QuietSR())

    shim = _install_transition_shim(davey, vstate)  # davey >= 0.2 needs prepare/execute_transition (py-cord never calls them)
    _state["applied"] = True
    _state["reason"] = f"applied (py-cord {ver}, davey {getattr(davey, '__version__', '?')}{shim})"
    log.info("DAVE receive fix applied (py-cord %s, davey %s)", ver, getattr(davey, "__version__", "?"))
    return _state["reason"]


async def report_after_join(vc, wait: float = 20.0) -> None:
    """After !join: log the DAVE handshake result once (ready / still pending / not used)."""
    import asyncio
    conn = getattr(vc, "_connection", None)
    t = 0.0
    while t < wait:
        dave = getattr(conn, "dave_session", None)
        if dave is not None and getattr(dave, "ready", False):
            note_ready(dave)
            return
        await asyncio.sleep(0.5)
        t += 0.5
    dave = getattr(conn, "dave_session", None)
    proto = getattr(conn, "dave_protocol_version", 0)
    if dave is None or proto == 0:
        log.info("DAVE not used on this call (protocol %s); audio is transport-encrypted only", proto)
    else:
        log.warning("DAVE handshake NOT complete after %.0fs: status=%s ready=%s epoch=%s; encrypted frames are "
                    "skipped until it is", wait, getattr(dave, "status", "?"), getattr(dave, "ready", "?"),
                    getattr(dave, "epoch", None))
