"""启动器的前端构建戳记：避免无关文件修改或失败构建导致每次启动都重建。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402


def _make_web(root: Path) -> Path:
    web = root / "apps" / "web"
    (web / "dist").mkdir(parents=True)
    (web / "src").mkdir(parents=True)
    (web / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")
    (web / "src" / "App.tsx").write_text("export default 1", encoding="utf-8")
    (web / "node_modules").mkdir(exist_ok=True)
    return web


def _freeze(path: Path, value: float) -> None:
    """把整棵树的 mtime 固定住，避免目录 mtime 让断言不稳定。"""
    for item in sorted(path.rglob("*"), reverse=True):
        os.utime(item, (value, value))
    os.utime(path, (value, value))


def _install_hooks(monkeypatch, tmp_path: Path, runs: list) -> None:
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/npm")
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: runs.append(a[0]))


def test_test_file_only_change_skips_rebuild(tmp_path, monkeypatch):
    web = _make_web(tmp_path)
    _freeze(web, 1_000_000.0)
    os.utime(web / "src" / "App.tsx", (2_000_000.0, 2_000_000.0))
    os.utime(web / "dist" / "index.html", (3_000_000.0, 3_000_000.0))
    # 只改测试文件：不参与打包，不应触发重建。
    (web / "src" / "App.test.tsx").write_text("test", encoding="utf-8")
    _freeze(web / "src", 4_000_000.0)
    os.utime(web / "src" / "App.tsx", (2_000_000.0, 2_000_000.0))
    os.utime(web / "dist" / "index.html", (3_000_000.0, 3_000_000.0))

    runs: list = []
    _install_hooks(monkeypatch, tmp_path, runs)
    assert launcher.ensure_web_build() == web / "dist"
    assert runs == []


def test_real_source_change_rebuilds_and_stamps(tmp_path, monkeypatch):
    web = _make_web(tmp_path)
    _freeze(web, 1_000_000.0)
    os.utime(web / "dist" / "index.html", (2_000_000.0, 2_000_000.0))
    os.utime(web / "src" / "App.tsx", (3_000_000.0, 3_000_000.0))

    runs: list = []
    _install_hooks(monkeypatch, tmp_path, runs)
    assert launcher.ensure_web_build() == web / "dist"
    assert runs and runs[0][:2] == ["/usr/bin/npm", "run"]
    assert launcher._read_build_stamp(web) == 3_000_000.0


def test_successful_build_is_not_rebuilt_again(tmp_path, monkeypatch):
    web = _make_web(tmp_path)
    _freeze(web, 1_000_000.0)
    os.utime(web / "dist" / "index.html", (2_000_000.0, 2_000_000.0))
    os.utime(web / "src" / "App.tsx", (3_000_000.0, 3_000_000.0))

    runs: list = []
    _install_hooks(monkeypatch, tmp_path, runs)
    launcher.ensure_web_build()
    assert len(runs) == 1
    launcher.ensure_web_build()
    assert len(runs) == 1


def test_failed_build_is_not_retried_on_every_launch(tmp_path, monkeypatch):
    web = _make_web(tmp_path)
    _freeze(web, 1_000_000.0)
    os.utime(web / "dist" / "index.html", (2_000_000.0, 2_000_000.0))
    os.utime(web / "src" / "App.tsx", (3_000_000.0, 3_000_000.0))

    runs: list = []

    def boom(*args, **_kwargs):
        runs.append(args[0])
        raise launcher.subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/npm")
    monkeypatch.setattr(launcher.subprocess, "run", boom)

    assert launcher.ensure_web_build() == web / "dist"
    assert len(runs) == 1
    assert launcher.ensure_web_build() == web / "dist"
    assert len(runs) == 1


def test_new_source_edit_retries_after_a_failed_build(tmp_path, monkeypatch):
    web = _make_web(tmp_path)
    _freeze(web, 1_000_000.0)
    os.utime(web / "dist" / "index.html", (2_000_000.0, 2_000_000.0))
    os.utime(web / "src" / "App.tsx", (3_000_000.0, 3_000_000.0))

    runs: list = []

    def boom(*args, **_kwargs):
        runs.append(args[0])
        raise launcher.subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: "/usr/bin/npm")
    monkeypatch.setattr(launcher.subprocess, "run", boom)
    launcher.ensure_web_build()
    assert len(runs) == 1

    os.utime(web / "src" / "App.tsx", (4_000_000.0, 4_000_000.0))
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: runs.append(a[0]))
    launcher.ensure_web_build()
    assert len(runs) == 2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
