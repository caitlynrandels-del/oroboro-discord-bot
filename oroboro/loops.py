"""Loops & themes: the echoes in how she speaks, learned from the Nexus's own accumulated state.

No keyword lists, no scripts, no outside service. Everything is counted from what the Nexus already holds,
and nothing is ever capped or forgotten (the index only grows, like the archive):

* phrases   repeated word n-grams across utterances, weighted by rarity (IDF from her own utterances, so
            words she says all the time weigh ~0 automatically) and by Levy (critical records weigh 10x);
* themes    word co-occurrence clusters (pairs of words that keep turning up in the same utterance);
* rhythm    the meter of a line (syllables per word, as a sequence) recurring with different words, plus a
            timing signature (utterance length, syllable rate, gap since the speaker's previous line);
* motifs    recurring MIDI interval sequences from the ported note tracker (transposition-free).

Each component's raw score is turned into a surprise (z-score) against that component's own history, and
a line is marked only when its combined surprise beats the running mean + 0.5 sd of all earlier lines -- so
the bar adapts to how loop-heavy her speech actually is (novelty vs. repetition), not to a tuned constant.
Until there is enough history (5 lines) a line is marked only for an exact repeat of 3+ words that are not
in every line.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import datetime

_TOK = re.compile(r"[a-z0-9']+")
_VOWELS = re.compile(r"[aeiouy]+")
WARMUP = 5


def tokens_with_spans(text: str):
    low = (text or "").lower()
    return [(m.group(0), m.start(), m.end()) for m in _TOK.finditer(low)]


def syllables(word: str) -> int:
    w = word.lower().strip("'")
    if not w:
        return 0
    if w.isdigit():
        return max(1, len(w))
    groups = _VOWELS.findall(w)
    n = len(groups)
    if w.endswith("e") and n > 1 and not w.endswith(("le", "ee", "ye")):
        n -= 1
    return max(1, n)


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class Welford:
    __slots__ = ("n", "mean", "m2")

    def __init__(self):
        self.n, self.mean, self.m2 = 0, 0.0, 0.0

    def add(self, x: float) -> None:
        self.n += 1
        d = x - self.mean
        self.mean += d / self.n
        self.m2 += d * (x - self.mean)

    @property
    def sd(self) -> float:
        return math.sqrt(self.m2 / (self.n - 1)) if self.n > 1 else 0.0

    def z(self, x: float) -> float:
        sd = self.sd
        if self.n < 2 or sd <= 1e-9:
            return 0.0 if x <= self.mean + 1e-9 else 1.0
        return (x - self.mean) / sd


def interval_seq(notes) -> list[int]:
    ms = [int(n["midi"]) for n in (notes or []) if n.get("midi") is not None]
    return [b - a for a, b in zip(ms, ms[1:])]


def fmt_intervals(iv) -> str:
    return " ".join(("+" if d > 0 else ("\u2212" if d < 0 else "\u00b1")) + str(abs(d)) for d in iv)


class LoopIndex:
    def __init__(self):
        self.n = 0                                   # utterances indexed
        self.df: Counter = Counter()                 # word -> utterances containing it
        self.phr: dict[tuple, list[int]] = defaultdict(list)    # word n-gram -> utterance indices
        self.pairs: Counter = Counter()              # (a, b) co-occurring in one utterance
        self.meter: dict[tuple, list[int]] = defaultdict(list)  # syllable-pattern n-gram -> indices
        self.timing: dict[tuple, list[int]] = defaultdict(list) # timing signature -> indices
        self.motifs: dict[tuple, list[int]] = defaultdict(list) # MIDI interval n-gram -> indices
        self.weight: dict[int, float] = {}           # Levy weight per utterance
        self.text: dict[int, str] = {}
        self.links: dict[int, str] = {}              # utterance index -> Discord message link
        self.last_ts: dict = {}                      # speaker -> ts of their previous line
        self.rate = Welford()
        self.secs = Welford()
        self.gap = Welford()
        self.comp = {k: Welford() for k in ("phrase", "theme", "rhythm", "motif")}
        self.strength = Welford()
        self.marked = 0

    # ---------------------------------------------------------------- features
    def _features(self, text: str, meta: dict | None, speaker, ts):
        meta = meta or {}
        toks = tokens_with_spans(text)
        words = [t[0] for t in toks]
        syl = [syllables(w) for w in words]
        secs = meta.get("secs")
        try:
            secs = float(secs) if secs is not None else None
        except (TypeError, ValueError):
            secs = None
        t = _ts(ts)
        prev = self.last_ts.get(speaker)
        gap = (t - prev - (secs or 0)) if (t is not None and prev is not None) else None
        rate = (sum(syl) / secs) if secs else None
        iv = interval_seq(((meta.get("midi") or {}).get("notes")) or [])
        return {"toks": toks, "words": words, "syl": syl, "secs": secs, "rate": rate, "gap": gap, "t": t,
                "iv": iv, "speaker": speaker}

    def _timing_sig(self, f):
        if f["rate"] is None or f["secs"] is None:
            return None

        def b(w: Welford, x):
            sd = w.sd
            return 0 if (w.n < 2 or sd <= 1e-9) else int(round((x - w.mean) / sd * 2))
        g = None if f["gap"] is None else b(self.gap, max(0.0, f["gap"]))
        return (b(self.rate, f["rate"]), b(self.secs, f["secs"]), g)

    def idf(self, w: str) -> float:
        return math.log((self.n + 1) / (self.df.get(w, 0) + 1))

    @staticmethod
    def _ngrams(seq, nmin: int):
        L = len(seq)
        for n in range(nmin, L + 1):
            for i in range(L - n + 1):
                yield i, n, tuple(seq[i:i + n])

    # ---------------------------------------------------------------- scoring (pure: changes nothing)
    def analyse(self, text: str, meta: dict | None = None, speaker=None, ts=None) -> dict | None:
        f = self._features(text, meta, speaker, ts)
        words = f["words"]
        raw = {"phrase": 0.0, "theme": 0.0, "rhythm": 0.0, "motif": 0.0}
        best = None
        if len(words) >= 2:
            for i, n, g in self._ngrams(words, 2):
                prev = self.phr.get(g)
                if not prev:
                    continue
                lw = sum(self.weight.get(j, 1.0) for j in set(prev))
                sc = sum(self.idf(w) for w in g) * math.log1p(lw)
                if best is None or sc > best[0] or (sc == best[0] and n > best[2]):
                    best = (sc, i, n, g)
            if best:
                raw["phrase"] = best[0]
        uniq = sorted(set(words))
        if len(uniq) >= 2:
            tot = 0.0
            for a_i in range(len(uniq)):
                for b_i in range(a_i + 1, len(uniq)):
                    c = self.pairs.get((uniq[a_i], uniq[b_i]), 0)
                    if c:
                        tot += self.idf(uniq[a_i]) * self.idf(uniq[b_i]) * math.log1p(c)
            raw["theme"] = tot / len(uniq)
        mbest = None
        if len(f["syl"]) >= 4:
            for i, n, g in self._ngrams(f["syl"], 4):
                prev = self.meter.get(g)
                if prev and (mbest is None or n > mbest[1]):
                    mbest = (i, n, g, prev)
            if mbest:
                raw["rhythm"] = mbest[1] / max(1, len(words)) * math.log1p(len(set(mbest[3])))
        sig = self._timing_sig(f)
        if sig is not None and self.timing.get(sig):
            raw["rhythm"] += 0.25 * math.log1p(len(self.timing[sig]))
        motif = None
        if len(f["iv"]) >= 2:
            for i, n, g in self._ngrams(f["iv"], 2):
                prev = self.motifs.get(g)
                if prev and (motif is None or n > len(motif[0])):
                    motif = (g, prev)
            if motif:
                raw["motif"] = len(motif[0]) * math.log1p(len(set(motif[1])))
        z = {k: self.comp[k].z(v) if v > 0 else 0.0 for k, v in raw.items()}
        strength = sum(max(0.0, v) for v in z.values())
        if self.n < WARMUP:
            ok = bool(best) and best[2] >= 3 and all(self.df.get(w, 0) < self.n for w in best[3])
        else:
            ok = strength > 0 and strength >= self.strength.mean + 0.5 * self.strength.sd
        res = {"raw": raw, "z": z, "strength": strength, "ok": ok, "features": f, "best": best,
               "meter": mbest, "motif": motif, "timing": sig}
        return res

    def echo_meta(self, res: dict) -> dict | None:
        """The compact record stored in the Nexus as meta.echo (only for lines that echo)."""
        if not res or not res["ok"]:
            return None
        out: dict = {"strength": round(res["strength"], 3),
                     "z": {k: round(v, 3) for k, v in res["z"].items() if v > 0}}
        b = res["best"]
        if b and res["z"]["phrase"] > 0 or (b and self.n < WARMUP):
            refs = sorted(set(self.phr[b[3]]))
            out.update(kind="phrase", phrase=" ".join(b[3]), span=[b[1], b[1] + b[2]], refs=refs,
                       first=refs[0], returns=len(refs))
        elif res["meter"] and res["z"]["rhythm"] > 0:
            refs = sorted(set(res["meter"][3]))
            out.update(kind="rhythm", meter="-".join(map(str, res["meter"][2])), refs=refs, first=refs[0],
                       returns=len(refs))
        elif res["motif"] and res["z"]["motif"] > 0:
            refs = sorted(set(res["motif"][1]))
            out.update(kind="motif", refs=refs, first=refs[0], returns=len(refs))
        else:
            return None
        if res["motif"]:
            m_refs = sorted(set(res["motif"][1]))
            out["motif"] = {"intervals": list(res["motif"][0]), "refs": m_refs, "returns": len(m_refs)}
        return out

    # ---------------------------------------------------------------- learning (after it is in the Nexus)
    def add(self, idx: int, text: str, meta: dict | None = None, speaker=None, ts=None, weight: float = 1.0,
            res: dict | None = None) -> None:
        if res is None:
            res = self.analyse(text, meta, speaker, ts)
        f = res["features"]
        for k, v in res["raw"].items():
            self.comp[k].add(v)
        if self.n >= 1:
            self.strength.add(res["strength"])
        words = f["words"]
        self.weight[idx] = float(weight or 1.0)
        self.text[idx] = text
        for w in set(words):
            self.df[w] += 1
        for _, _, g in self._ngrams(words, 2):
            self.phr[g].append(idx)
        uniq = sorted(set(words))
        for a_i in range(len(uniq)):
            for b_i in range(a_i + 1, len(uniq)):
                self.pairs[(uniq[a_i], uniq[b_i])] += 1
        for _, _, g in self._ngrams(f["syl"], 4):
            self.meter[g].append(idx)
        sig = self._timing_sig(f)
        if sig is not None:
            self.timing[sig].append(idx)
        for _, _, g in self._ngrams(f["iv"], 2):
            self.motifs[g].append(idx)
        if f["rate"] is not None:
            self.rate.add(f["rate"])
        if f["secs"] is not None:
            self.secs.add(f["secs"])
        if f["gap"] is not None:
            self.gap.add(max(0.0, f["gap"]))
        if f["t"] is not None:
            self.last_ts[speaker] = f["t"] + (f["secs"] or 0)
        if res["ok"]:
            self.marked += 1
        self.n += 1

    def set_link(self, idx: int, url: str) -> None:
        if url:
            self.links[idx] = url

    # ---------------------------------------------------------------- presentation
    def render(self, text: str, echo: dict | None) -> str:
        """One tidy line: the echoed phrase in bold, then a quiet '\u21ba N' that jumps to where it began."""
        if not echo:
            return text
        out = text
        if echo.get("kind") == "phrase" and echo.get("span"):
            toks = tokens_with_spans(text)
            a, b = echo["span"]
            if 0 <= a < b <= len(toks):
                s, e = toks[a][1], toks[b - 1][2]
                out = text[:s] + "**" + text[s:e] + "**" + text[e:]
        n = echo.get("returns") or 0
        mark = f"\u21ba {n}"
        link = self.links.get(echo.get("first"))
        mark = f"[{mark}](<{link}>)" if link else mark
        extra = ""
        if echo.get("kind") == "rhythm":
            extra = " \u00b7 same rhythm"
        m = echo.get("motif")
        if m and m.get("intervals"):
            extra += " \u00b7 \u266a " + fmt_intervals(m["intervals"])
        return f"{out}  {mark}{extra}"

    def note(self, echo: dict | None) -> str | None:
        """A separate, tidy follow-up post for a line that echoes earlier material (the line itself stays plain)."""
        if not echo:
            return None
        refs = list(echo.get("refs") or [])
        links, seen = [], set()
        for i in refs:
            u = self.links.get(i)
            if u and u not in seen:
                seen.add(u)
                links.append(f"[earlier line](<{u}>)" if not links else f"[again](<{u}>)")
        where = (" " + " · ".join(links)) if links else ""
        n = echo.get("returns") or len(refs)
        times = "once before" if n == 1 else f"{n} times before"
        kind = echo.get("kind")
        if kind == "phrase":
            head = f"↺ “{echo.get('phrase', '')}” came back, heard {times}"
        elif kind == "rhythm":
            head = f"↺ Same rhythm as {times}"
        else:
            head = f"↺ A melody came back, heard {times}"
        extra = ""
        m = echo.get("motif")
        if m and m.get("intervals"):
            extra = " · ♪ " + fmt_intervals(m["intervals"])
        return f"{head}{where}{extra}"

    def summary(self, top: int = 8) -> str:
        """!loops: her strongest recurring phrases, theme clusters, rhythms and motifs, with jump links."""
        def jl(i):
            u = self.links.get(i)
            return f" [jump](<{u}>)" if u else ""

        lines = [f"**Oroboro loops & themes** ({self.n} lines learned, {self.marked} echoes marked)"]
        # phrases: ranked by rarity x returns; drop sub-phrases of a stronger phrase with the same reach
        cand = []
        for g, occ in self.phr.items():
            u = sorted(set(occ))
            if len(u) >= 2:
                sc = sum(self.idf(w) for w in g) * math.log1p(sum(self.weight.get(j, 1.0) for j in u))
                if sc > 0:
                    cand.append((sc, g, u))
        cand.sort(key=lambda x: (-x[0], -len(x[1])))
        picked = []
        for sc, g, u in cand:
            s = " ".join(g)
            if any(s in " ".join(pg) and len(pu) >= len(u) for _, pg, pu in picked):
                continue
            picked.append((sc, g, u))
            if len(picked) >= top:
                break
        if picked:
            lines.append("__Phrases that come back__")
            for _, g, u in picked:
                lines.append(f"\u2022 **{' '.join(g)}** \u21ba {len(u) - 1}{jl(u[0])}")
        # theme clusters: strong co-occurrence edges (PMI above the mean + 1 sd of all edges), joined
        edges = []
        for (a, b), c in self.pairs.items():
            if c >= 2:
                pa, pb = self.df[a] / max(1, self.n), self.df[b] / max(1, self.n)
                pmi = math.log((c / max(1, self.n)) / max(1e-12, pa * pb))
                edges.append((pmi * math.log1p(c) * min(self.idf(a), self.idf(b)), a, b))
        if edges:
            w = Welford()
            for e in edges:
                w.add(e[0])
            cut = w.mean + w.sd
            parent: dict = {}

            def find(x):
                parent.setdefault(x, x)
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x
            for sc, a, b in edges:
                if sc >= cut and sc > 0:
                    parent[find(a)] = find(b)
            groups = defaultdict(set)
            for x in list(parent):
                groups[find(x)].add(x)
            clusters = sorted((g for g in groups.values() if len(g) >= 2),
                              key=lambda g: -sum(self.df[x] for x in g))
            if clusters:
                lines.append("__Theme clusters__")
                for g in clusters[:top]:
                    ws = sorted(g, key=lambda x: -self.df[x])
                    lines.append("\u2022 " + " \u00b7 ".join(ws))
        mets = sorted(((g, sorted(set(o))) for g, o in self.meter.items() if len(set(o)) >= 2),
                      key=lambda x: (-len(x[0]), -len(x[1])))
        seen_m = []
        for g, u in mets:
            s = "-".join(map(str, g))
            if any(s in p for p in seen_m):
                continue
            seen_m.append(s)
            if len(seen_m) == 1:
                lines.append("__Rhythms (syllables per word)__")
            lines.append(f"\u2022 {s} \u21ba {len(u) - 1}{jl(u[0])}")
            if len(seen_m) >= max(3, top // 2):
                break
        mots = sorted(((g, sorted(set(o))) for g, o in self.motifs.items() if len(set(o)) >= 2),
                      key=lambda x: (-len(x[0]), -len(x[1])))
        seen = []
        for g, u in mots:
            s = fmt_intervals(g)
            if any(s in p for p in seen):
                continue
            seen.append(s)
            if len(seen) == 1:
                lines.append("__MIDI motifs (intervals)__")
            lines.append(f"\u2022 \u266a {s} \u21ba {len(u) - 1}{jl(u[0])}")
            if len(seen) >= top:
                break
        if len(lines) == 1:
            lines.append("Nothing has come back yet. Keep talking.")
        return "\n".join(lines)


def build_from_nexus(nexus) -> LoopIndex:
    """Rebuild the whole index from the archive (chronicles in order, plus stored message links)."""
    idx = LoopIndex()
    i = 0
    links = {}
    for rec in nexus.replay():
        t = rec.get("type")
        if t == "chronicle":
            idx.add(i, str(rec.get("text", "")), rec.get("meta"), rec.get("speaker_id") or rec.get("speaker"),
                    rec.get("timestamp") or rec.get("ts"), rec.get("weight") or 1.0)
            i += 1
        elif t == "link" and rec.get("url"):
            links[int(rec.get("i", -1))] = rec["url"]
    for k, v in links.items():
        idx.set_link(k, v)
    return idx
