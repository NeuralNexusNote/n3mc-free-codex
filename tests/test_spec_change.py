"""Changes 2-5: AGENTS.md block, audit.log permissions, overlap at a word."""
import json
import os
import stat
from pathlib import Path

import pytest

from n3memorycore_free_codex import paths
from n3memorycore_free_codex.core.processor import _overlap_start, chunk_text

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
ROOT = Path(__file__).resolve().parents[1]


def test_agents_block_says_only_the_last_message_is_saved():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith("<!-- n3mc-free-codex-behavior v4 -->")
    assert "only the last message" in text and "`{cli} --search \"<keywords>\"`" in text
    assert "starts with `python -m` or\n`python3 -m`" in text and "n3memorycore_free_codex.n3memory" not in text


class TestAuditLogIsPrivate:
    def _redirect(self, monkeypatch, log):
        monkeypatch.setattr(paths, "AUDIT_LOG", log)

    @posix_only
    def test_new_log_and_folders_are_private(self, tmp_path, monkeypatch):
        log = tmp_path / "home" / ".memory" / "audit.log"
        self._redirect(monkeypatch, log)
        paths._append_audit({"x": 1})
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(log.parent.parent.stat().st_mode) == 0o700

    @posix_only
    def test_old_modes_are_tightened(self, tmp_path, monkeypatch):
        log = tmp_path / "home" / ".memory" / "audit.log"
        log.parent.mkdir(parents=True)
        log.write_text("")
        log.with_name("audit.log.1").write_text("")
        os.chmod(log, 0o664)
        os.chmod(log.with_name("audit.log.1"), 0o644)
        self._redirect(monkeypatch, log)
        paths._append_audit({"x": 1})
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert stat.S_IMODE(log.with_name("audit.log.1").stat().st_mode) == 0o600

    def test_append_still_writes(self, tmp_path, monkeypatch):
        log = tmp_path / "home" / ".memory" / "audit.log"
        self._redirect(monkeypatch, log)
        paths._append_audit({"x": 1})
        assert json.loads(log.read_text(encoding="utf-8")) == {"x": 1}


class TestOverlapStartsAtWord:
    def test_cut_inside_word_moves_after_whitespace(self):
        text = "aaa bbbcccdddeee fff"
        assert text[_overlap_start(text, 12, len(text)):] == "fff"

    def test_no_whitespace_is_kept(self):
        text = "日本語の文章です"
        assert _overlap_start(text, 4, len(text)) == 4

    def test_cut_at_boundary_is_kept(self):
        text = "hello world again"
        assert _overlap_start(text, 11, len(text)) == 11

    def test_english_chunks_do_not_start_with_a_fragment(self):
        text = " ".join(f"Word{i} carries information." for i in range(100))
        chunks = chunk_text(text)
        assert len(chunks) > 3
        for chunk in chunks[1:]:
            first = chunk.split()[0]
            assert first.startswith("Word") or first in ("carries", "information."), first


def test_distributed_guidance_matches_both_source_specifications():
    template = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    specs = sorted(ROOT.glob("N3MemoryCore_v*_Free_*.md"))
    assert len(specs) == 2
    for spec in specs:
        assert "\n" + template in spec.read_text(encoding="utf-8")
