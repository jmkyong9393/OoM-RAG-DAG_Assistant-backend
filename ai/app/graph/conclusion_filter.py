"""답변 스트림에서 근거를 대지 못한 글을 걸러 낸다.

① 근거 마커 없이 '따라서'로 다시 맺는 문장 ② 번호 없는 마커 자리([P…] · [N…] — 모델이 지시문의 예시 글자를 그대로 쓴 것).
②가 규정 관계 문장('이 조치는' · '이 부분은')에 붙었으면 문장째 버리고, 그 밖의 문장에서는 그 글자만 뗀다. 답변의 첫 문장은 버리지 않는다."""
from __future__ import annotations

import re

_CONCLUSION = "따라서"
_RELATION = ("이 조치는", "이 부분은")
_HEADS = (_CONCLUSION, *_RELATION)   # 끝까지 쥐고 판정하는 문장 머리
_MARKER_RE = re.compile(r"\[[PN]\d+\]")
_BLANK_RE = re.compile(r"[ \t]*\[[PN](?:…|\.{1,3})?\]")
# 조각 끝에 걸친 마커 자리와 그 앞 공백 — 다음 조각을 봐야 번호가 있는지 안다
_BLANK_TAIL_RE = re.compile(r"[ \t]*(?:\[(?:[PN](?:…|\.{1,3})?)?)?$")
# 문장 머리: 앞 문장의 끝(마침표 + 공백) 또는 줄바꿈 바로 뒤
_BOUNDARY_RE = re.compile(r"(?:[.!?][\"'”’)]?\s+|\n\s*)$")
# 쥐고 있는 문장의 끝: 마침표 + 공백 뒤에 다음 글이 시작될 때(마침표 뒤에 붙는 마커는 그 문장의 것), 또는 줄바꿈
_END_RE = re.compile(r"[.!?][\"'”’)]?(\s+)(?=[^\s\[])|(?=\n)")


class ConclusionFilter:
    """feed(조각) · close() 가 내보낼 글을 돌려준다. 판정할 머리로 시작하는 문장만 끝날 때까지 쥐고, 나머지는 받은 대로 흘린다."""

    def __init__(self) -> None:
        self._pending = ""
        self._context = ""       # 이미 내보낸 글의 끝부분 — 문장 머리인지 볼 때 쓴다
        self._holding = False
        self.dropped: list[str] = []

    def feed(self, piece: str) -> str:
        self._pending += piece
        return self._drain(final=False)

    def close(self) -> str:
        return self._drain(final=True)

    def _emit(self, out: list[str], text: str) -> None:
        text = _BLANK_RE.sub("", text)
        if text:
            out.append(text)
            self._context = (self._context + text)[-8:]

    @staticmethod
    def _keeps(sentence: str) -> bool:
        if sentence.startswith(_CONCLUSION):
            return bool(_MARKER_RE.search(sentence))
        return not _BLANK_RE.search(sentence)

    def _drain(self, final: bool) -> str:
        out: list[str] = []
        while self._pending:
            if self._holding:
                m = _END_RE.search(self._pending)
                if not m and not final:
                    break
                if m and m.group(1) is not None:
                    cut, gap = m.start(1), m.group(1)
                else:
                    cut, gap = (m.start() if m else len(self._pending)), ""
                sentence, self._pending = self._pending[:cut], self._pending[cut + len(gap):]
                self._holding = False
                if self._keeps(sentence):
                    self._emit(out, sentence + gap)
                else:
                    self.dropped.append(sentence.strip())
                    self._emit(out, "\n" * gap.count("\n"))   # 문단 나눔은 살린다
                continue
            start, wait = self._find_head(final)
            if start is None:
                cut = len(self._pending) if final else _BLANK_TAIL_RE.search(self._pending).start()
                self._emit(out, self._pending[:cut])
                self._pending = self._pending[cut:]
                break
            self._emit(out, self._pending[:start])
            self._pending = self._pending[start:]
            if wait:
                break
            self._holding = True
        return "".join(out)

    def _find_head(self, final: bool) -> tuple[int | None, bool]:
        """문장 머리에 놓인 판정 대상의 가장 앞 위치. 조각이 머리 중간('따' · '이 조')에서 끊겼으면 (위치, 기다림)."""
        best: tuple[int | None, bool] = (None, False)
        for head in _HEADS:
            i = self._pending.find(head[0])
            while i != -1:
                rest = self._pending[i:i + len(head)]
                partial = len(rest) < len(head) and head.startswith(rest) and not final
                if (rest == head or partial) and _BOUNDARY_RE.search(self._context + self._pending[:i]):
                    if best[0] is None or i < best[0] or (i == best[0] and not partial):
                        best = (i, partial)
                    break
                i = self._pending.find(head[0], i + 1)
        return best
