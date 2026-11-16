"""对抗性场景 6：配置热重载 —— 改 providers.yaml 后新路由生效，不重启进程。

验证点：
1. mtime 检测：改文件 → 下一个请求自动重载（无需重启、无需 SIGHUP）；
2. SIGHUP 等价路径：``engine.on_sighup()`` 强制重载；
3. 重载后**真正换了账号**：新配置里的账号被创建、被删除的账号不再被调用；
4. 坏配置不允许打挂在线服务：重载失败 → 保留旧配置 + 记录 last_error。
"""

from __future__ import annotations

import os

import pytest

from asr_gateway.config import ConfigManager, load_dotenv, parse_config
from asr_gateway.errors import ConfigError
from support import FAKES, build_engine, make_wav, render_config, run, tenant_provider, write_config

SHORT_ONLY = ("short",)
QUOTA = {"short": {"monthly": 100, "unit": "count"}}


def _touch(path, *, delta: float = 5.0) -> None:
    """把 mtime 往前推，避免同一秒内两次写入导致 mtime 未变化（不同文件系统精度不同）。"""
    stat = path.stat()
    os.utime(path, (stat.st_atime + delta, stat.st_mtime + delta))


def test_config_change_takes_effect_without_restart(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=QUOTA)],
    )
    wav = make_wav(1.0)
    cfg_path = engine.snapshot().source_path
    revision_before = engine.snapshot().revision

    first = run(engine.service.transcribe_short(data=wav, filename="a.wav"))
    assert first["provider"] == "tencent-acc1"
    assert FAKES["tencent-acc1"].calls == 1

    # ---- 运维改配置：acc1 下线，换成 acc9（新账号新密钥） ----
    write_config(
        cfg_path,
        providers=[
            tenant_provider("tencent-acc9", priority=5, capabilities=SHORT_ONLY, quota=QUOTA, secrets="env:TENCENT_2")
        ],
        settings={"reconcile": {"enabled": False}},
    )
    _touch(cfg_path)

    # 不重启进程：refresh_config 走 mtime 检测
    assert engine.refresh_config() is True
    pool = engine.snapshot()
    assert pool.revision == revision_before + 1
    assert [p.name for p in pool.providers] == ["tencent-acc9"]

    second = run(engine.service.transcribe_short(data=wav, filename="b.wav"))
    assert second["provider"] == "tencent-acc9", "热重载后必须用新账号"
    assert second["text"] == "transcript-from-tencent-acc9"
    assert FAKES["tencent-acc1"].calls == 1, "已被移除的账号不应再被调用"

    health = engine.health()
    assert [p["name"] for p in health["providers"]] == ["tencent-acc9"]
    assert health["config"]["revision"] == pool.revision


def test_no_change_means_no_reload(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
    )
    assert engine.refresh_config() is False
    assert engine.refresh_config() is False
    assert engine.config.reload_count == 1


def test_sighup_equivalent_force_reload(tmp_path):
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
    )
    cfg_path = engine.snapshot().source_path
    # 注意：这里不推 mtime，模拟「运维显式发 SIGHUP，要求强制重读」
    write_config(
        cfg_path,
        providers=[
            tenant_provider("tencent-acc2", priority=10, capabilities=SHORT_ONLY, quota=QUOTA, secrets="env:TENCENT_2")
        ],
        settings={"reconcile": {"enabled": False}},
    )
    engine.on_sighup()
    assert [p.name for p in engine.snapshot().providers] == ["tencent-acc2"]
    assert engine.snapshot().revision == 2

    result = run(engine.service.transcribe_short(data=make_wav(1.0), filename="a.wav"))
    assert result["provider"] == "tencent-acc2"


def test_broken_config_keeps_previous_config_alive(tmp_path):
    """配置写错不能把在线服务打挂：保留旧配置 + 记录 last_error。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
    )
    cfg_path = engine.snapshot().source_path

    cfg_path.write_text("settings:\n  on_quota_exhausted: 乱填的值\nproviders: []\n", encoding="utf-8")
    _touch(cfg_path)
    assert engine.refresh_config() is False
    assert engine.config.last_error is not None
    assert "on_quota_exhausted" in engine.config.last_error

    # 旧配置仍在服务
    assert [p.name for p in engine.snapshot().providers] == ["tencent-acc1"]
    result = run(engine.service.transcribe_short(data=make_wav(1.0), filename="a.wav"))
    assert result["provider"] == "tencent-acc1"
    assert engine.health()["config"]["last_error"] is not None


def test_quota_policy_switch_is_hot_reloadable(tmp_path):
    """额度耗尽策略也能热改（failover → strict），不用重启。"""
    engine = build_engine(
        tmp_path,
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota={"short": {"monthly": 1, "unit": "count"}}),
            tenant_provider(
                "tencent-acc2",
                priority=20,
                capabilities=SHORT_ONLY,
                quota={"short": {"monthly": 5, "unit": "count"}},
                secrets="env:TENCENT_2",
            ),
        ],
        settings={"on_quota_exhausted": "strict"},
    )
    assert engine.snapshot().settings.on_quota_exhausted == "strict"

    cfg_path = engine.snapshot().source_path
    write_config(
        cfg_path,
        providers=[
            tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota={"short": {"monthly": 1, "unit": "count"}}),
            tenant_provider(
                "tencent-acc2",
                priority=20,
                capabilities=SHORT_ONLY,
                quota={"short": {"monthly": 5, "unit": "count"}},
                secrets="env:TENCENT_2",
            ),
        ],
        settings={"on_quota_exhausted": "failover"},
    )
    _touch(cfg_path)
    assert engine.refresh_config() is True
    assert engine.snapshot().settings.on_quota_exhausted == "failover"

    run(engine.service.transcribe_short(data=make_wav(1.0), filename="a.wav"))
    # acc1 用尽 → failover 生效（strict 时会报错）
    second = run(engine.service.transcribe_short(data=make_wav(1.0), filename="b.wav"))
    assert second["provider"] == "tencent-acc2"


# --------------------------------------------------------------------------- #
# 配置层单元约束（错误的配置必须在加载期就炸）
# --------------------------------------------------------------------------- #
def test_quota_must_be_explicit(tmp_path):
    """声明了能力却没写对应额度 → 配置错误（额度护栏默认拒绝，不允许隐式无限量）。"""
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[
            tenant_provider(
                "acc1", capabilities=("short", "stream"), quota={"short": {"monthly": 3, "unit": "count"}}
            )
        ],
        settings={},
    )
    with pytest.raises(ConfigError) as excinfo:
        parse_config(cfg.read_text(encoding="utf-8"), source_path=cfg, env={})
    assert "quota" in excinfo.value.message
    assert "stream" in excinfo.value.message


def test_quota_unlimited_must_be_explicit(tmp_path):
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("acc1", capabilities=("short",), quota={"short": {"unit": "count"}})],
        settings={},
    )
    with pytest.raises(ConfigError) as excinfo:
        parse_config(cfg.read_text(encoding="utf-8"), source_path=cfg, env={})
    assert "monthly" in excinfo.value.message or "unlimited" in excinfo.value.message


def test_settings_quota_policy_by_biz(tmp_path):
    pool = parse_config(
        render_config(
            providers=[tenant_provider("acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
            settings={"on_quota_exhausted": "failover", "on_quota_exhausted_by_biz": {"short": "strict"}},
        ),
        source_path=tmp_path / "providers.yaml",
        env={"TENCENT_SECRET_ID": "id", "TENCENT_SECRET_KEY": "key"},
    )
    assert pool.settings.quota_policy("short") == "strict"
    assert pool.settings.quota_policy("file") == "failover"


def test_dotenv_does_not_override_real_env(tmp_path, monkeypatch):
    """12-factor：真实环境变量优先于 .env 文件（.env 只做本地兜底）。"""
    env_file = tmp_path / ".env"
    env_file.write_text('TENCENT_SECRET_ID=from_file\nTENCENT_ONLY_IN_FILE=yes\n', encoding="utf-8")
    monkeypatch.setenv("TENCENT_SECRET_ID", "from_process")
    loaded = load_dotenv(env_file)
    assert loaded["TENCENT_SECRET_ID"] == "from_file"
    assert os.environ["TENCENT_SECRET_ID"] == "from_process"
    assert os.environ["TENCENT_ONLY_IN_FILE"] == "yes"


def test_same_mtime_skips_reload_different_mtime_switches_route(tmp_path):
    """mtime 相同（内容字节也相同）不重载；mtime 被显式推后才切换路由。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=QUOTA)],
    )
    cfg = engine.snapshot().source_path
    wav = make_wav(1.0)
    original_ns = cfg.stat().st_mtime_ns

    cfg.write_bytes(cfg.read_bytes())
    os.utime(cfg, ns=(original_ns, original_ns))
    assert cfg.stat().st_mtime_ns == original_ns
    assert engine.refresh_config() is False
    assert run(engine.service.transcribe_short(data=wav, filename="a.wav"))["provider"] == "tencent-acc1"
    assert FAKES["tencent-acc1"].calls == 1

    write_config(
        cfg,
        providers=[
            tenant_provider("tencent-acc2", priority=10, capabilities=SHORT_ONLY, quota=QUOTA, secrets="env:TENCENT_2")
        ],
        settings={"reconcile": {"enabled": False}},
    )
    bumped = original_ns + 5_000_000_000
    os.utime(cfg, ns=(bumped, bumped))
    assert cfg.stat().st_mtime_ns != original_ns
    assert engine.refresh_config() is True
    assert run(engine.service.transcribe_short(data=wav, filename="b.wav"))["provider"] == "tencent-acc2"
    assert FAKES["tencent-acc1"].calls == 1, "mtime 变化后不得再调用已下线的账号"


def test_sighup_reloads_when_mtime_is_pinned(tmp_path):
    """内容已换、但 mtime 钉在「已经观察过」的值上：普通 refresh 跳过，SIGHUP 仍强制重载。"""
    engine = build_engine(
        tmp_path,
        providers=[tenant_provider("tencent-acc1", priority=10, capabilities=SHORT_ONLY, quota=QUOTA)],
    )
    cfg = engine.snapshot().source_path
    assert engine.refresh_config() is False

    write_config(
        cfg,
        providers=[
            tenant_provider("tencent-acc2", priority=10, capabilities=SHORT_ONLY, quota=QUOTA, secrets="env:TENCENT_2")
        ],
        settings={"reconcile": {"enabled": False}},
    )
    pinned = cfg.stat().st_mtime_ns
    os.utime(cfg, ns=(pinned, pinned))
    # 把「上次看到的指纹」对齐到钉住之后的 mtime/size，模拟文件没有新的 mtime。
    engine.config._stat = (cfg.stat().st_mtime, cfg.stat().st_size)
    assert cfg.stat().st_mtime_ns == pinned
    assert engine.refresh_config() is False
    assert [p.name for p in engine.snapshot().providers] == ["tencent-acc1"]

    engine.on_sighup()
    assert [p.name for p in engine.snapshot().providers] == ["tencent-acc2"]
    result = run(engine.service.transcribe_short(data=make_wav(1.0), filename="a.wav"))
    assert result["provider"] == "tencent-acc2"
    assert FAKES["tencent-acc1"].calls == 0


def test_config_manager_snapshot_and_mark_dirty(tmp_path):
    cfg = write_config(
        tmp_path / "providers.yaml",
        providers=[tenant_provider("acc1", capabilities=SHORT_ONLY, quota=QUOTA)],
        settings={},
    )
    manager = ConfigManager(cfg, env={"TENCENT_SECRET_ID": "id", "TENCENT_SECRET_KEY": "key"})
    assert manager.snapshot().revision == 1
    manager.mark_dirty()
    assert manager.maybe_reload() is True
    assert manager.snapshot().revision == 2
    assert manager.reload_count == 2
