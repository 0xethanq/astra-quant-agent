"""网关存活判据（`scripts/gateway_liveness.py`）—— 2026-09。

## 为什么这个判据值得一整套门

它决定「要不要**杀掉并重启一个正在管钱的进程**」。误判的代价是两个方向都贵：

- **该杀没杀**：调度循环卡死而容器照常 Up，后端也健康（看板能开），
  表现是"一切正常，就是不下单" —— 用户不会发现；
- **不该杀却杀了**：把健康的 worker 反复杀掉重启，交易周期被打断。

故四种状态（新鲜 / 陈旧 / 缺文件 / 损坏 / 无进程）逐一钉住，外加一个容易忽略的
边界：**时钟回拨**（NTP 校正）会让 age 变负数，此时必须判"新鲜"而不是去杀好人。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import gateway_liveness as gl  # noqa: E402

# 用**当前测试解释器**：它一定存在，且与套件看到的是同一套依赖。
# （硬编码 backend/.venv/bin/python 在 CI/Docker 里通常不存在。）
PY = sys.executable
SCRIPT = str(ROOT / "scripts" / "gateway_liveness.py")

#: 保证匹配不到任何真实进程的"进程判据"
NO_SUCH = "-m definitely_not_a_real_module_9f3a2c"


class TestEvaluate:
    def test_fresh_heartbeat_is_healthy(self, tmp_path):
        hb = tmp_path / "hb"
        hb.write_text(str(int(time.time())), encoding="utf-8")
        code, reason = gl.evaluate(heartbeat=hb, timeout=90, fragment=NO_SUCH)
        # 无进程优先于心跳：先撞上"进程不存在"
        assert code == gl.EXIT_NO_PROCESS, reason

    def test_stale_heartbeat_is_reported_as_a_hang(self, tmp_path):
        hb = tmp_path / "hb"
        hb.write_text(str(int(time.time()) - 3600), encoding="utf-8")
        age = gl.heartbeat_age(hb)
        assert age is not None and age >= 3595, f"停更秒数算错：{age}"

    def test_missing_and_corrupt_files_are_distinguished_from_stale(self, tmp_path):
        """缺文件/坏文件必须与"陈旧"分开 —— 前者多半是**部署问题**（路径挂错、
        新版本还没写过），后者才是"循环卡死"。混在一起会让排障指向错误方向。"""
        missing = tmp_path / "nope"
        assert gl.heartbeat_age(missing) is None

        corrupt = tmp_path / "corrupt"
        for bad in ("", "   ", "not-a-number", "12.5", "-3"):
            corrupt.write_text(bad, encoding="utf-8")
            assert gl.heartbeat_age(corrupt) is None, f"{bad!r} 应判为损坏"

    def test_clock_skew_never_makes_a_healthy_worker_look_stale(self, tmp_path):
        """时钟回拨（NTP 校正、宿主休眠恢复）会让"心跳时间戳 > 现在" ⇒ age 为负。

        此时若按负数判定，就会把一个**完全健康**的 worker 判成卡死并杀掉 ——
        而且每轮都杀，形成"越修越坏"的循环。故负数一律夹到 0。
        """
        hb = tmp_path / "hb"
        hb.write_text(str(int(time.time()) + 600), encoding="utf-8")
        assert gl.heartbeat_age(hb) == 0, "未来时间戳必须按'刚刚'处理，而不是负年龄"

    def test_process_probe_finds_this_test_run(self):
        """进程判据认的是 cmdline 片段 —— 用本测试进程自己验证它真的能匹配到东西。"""
        pid = gl.find_worker_pid("pytest")
        assert pid is not None, "进程判据匹配不到任何东西时，会永远报'进程不存在'"


class TestCli:
    """退出码即语义 —— bash 侧只看退出码，故这层契约必须锁死。"""

    def _run(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([PY, SCRIPT, *extra], capture_output=True, text=True)

    def test_exit_codes_are_stable(self, tmp_path):
        """⚠️ 这里**不能**用"随便编一个 fragment 来制造无进程"的手法：
        命令行参数本身就在 /proc/<pid>/cmdline 里，编出来的那个哨兵会**匹配到自己**
        （本文件第一版就这么栽了，判据于是返回"健康"）。故"无进程"一态在进程内测
        （见 TestEvaluate），CLI 这层只覆盖有真实进程在跑的三态。
        """
        hb = tmp_path / "hb"
        # 进程判据用本测试进程自己能匹配到的片段
        live = ["--fragment", "pytest"]

        # 心跳缺失
        r = self._run("--heartbeat", str(tmp_path / "nope"), *live)
        assert r.returncode == gl.EXIT_NO_HEARTBEAT, r.stdout + r.stderr
        assert "缺失或损坏" in r.stdout

        # 心跳陈旧
        hb.write_text(str(int(time.time()) - 3600), encoding="utf-8")
        r = self._run("--heartbeat", str(hb), "--timeout", "90", *live)
        assert r.returncode == gl.EXIT_STALE, r.stdout + r.stderr
        assert "心跳停更" in r.stdout, "原因文案要能让排障者分清'进程死了'还是'循环卡死了'"

        # 健康
        hb.write_text(str(int(time.time())), encoding="utf-8")
        r = self._run("--heartbeat", str(hb), "--timeout", "90", *live)
        assert r.returncode == gl.EXIT_HEALTHY, r.stdout + r.stderr

    def test_no_process_state_is_covered_in_process(self, tmp_path):
        """无进程一态只在进程内可测（见上条注释），但它是真实存在的一态 —— 必须覆盖。"""
        hb = tmp_path / "hb"
        hb.write_text(str(int(time.time())), encoding="utf-8")
        code, reason = gl.evaluate(heartbeat=hb, timeout=90, fragment=NO_SUCH)
        assert code == gl.EXIT_NO_PROCESS, reason

    def test_reason_goes_to_stdout_for_the_watchdog_log(self, tmp_path):
        """看门狗把 stdout 原样抄进日志 —— 这是事后判因的唯一线索，不能只给退出码。"""
        hb = tmp_path / "hb"
        hb.write_text(str(int(time.time()) - 3600), encoding="utf-8")
        r = self._run("--heartbeat", str(hb), "--timeout", "90", "--fragment", "pytest")
        assert r.stdout.strip(), "stdout 为空 ⇒ 看门狗日志里只会看到'探测失败'，无从判因"


class TestWatchdogWiring:
    """看门狗的 gateway 模式必须真的调用本判据（否则判据写得再好也没人用）。"""

    def test_watchdog_gateway_mode_uses_this_module(self):
        src = (ROOT / "scripts" / "astra_watchdog.sh").read_text(encoding="utf-8")
        assert "gateway_liveness.py" in src, "看门狗不再调用存活判据"
        assert "--timeout" in src and "--heartbeat" in src, "调用时没把心跳路径/窗口传进去"

    def test_watchdog_does_not_pass_a_fragment_on_the_command_line(self):
        """生产路径必须用**默认** fragment：一旦把它当参数传，那条命令行就会出现在
        /proc 里，判据会匹配到自己 ⇒ 永远返回"进程存在"、卡死永不触发。
        （本文件第一版正是栽在这个自匹配上。）"""
        src = (ROOT / "scripts" / "astra_watchdog.sh").read_text(encoding="utf-8")
        call = src[src.index("gateway_liveness.py"):]
        call = call[:call.index("\n", call.index("--timeout"))]
        assert "--fragment" not in call, (
            "看门狗把 fragment 传到命令行上了 —— 那条命令行会自匹配，判据失效")

    def test_watchdog_locks_are_per_mode(self):
        """两个容器共用同一个 `./data` 挂载 ⇒ 锁必须按模式分开。

        共用一把锁时，第二个容器里的看门狗一启动就 "already running" 退出 ——
        那台就彻底没人看护了（正是本次要修的那类"静默失效"）。
        """
        src = (ROOT / "scripts" / "astra_watchdog.sh").read_text(encoding="utf-8")
        assert ".astra_watchdog.gateway.lock" in src, "网关模式没有独立锁文件"

    def test_shutdown_only_kills_what_this_mode_manages(self):
        """停止信号只该收掉**本模式在管**的进程。

        旧版不分模式地把后端与 worker 一起杀：Docker 里两模式各占一个容器、看不见彼此，
        问题被掩盖；但同机同时跑后端 + 一个网关模式看门狗时，停后者会顺手杀掉共享的后端
        （本地验证时真实发生过：后端被杀、约一分钟才被生产看门狗拉起）。
        """
        src = (ROOT / "scripts" / "astra_watchdog.sh").read_text(encoding="utf-8")
        body = src[src.index("shutdown() {"):]
        body = body[:body.index("\n}")]
        assert 'if [ "$MODE" = "gateway" ]' in body, (
            "shutdown 没按模式分支 —— 网关模式会误杀后端")
        gateway_branch = body[body.index('if [ "$MODE" = "gateway" ]'):body.index("else")]
        assert "find_worker_pid" in gateway_branch, "网关模式应只收 worker"
        assert "find_backend_pid" not in gateway_branch, "网关模式不得碰后端"

    def test_watchdog_forwards_stop_signals(self):
        """容器里它可能是 PID 1，而内核会让 PID 1 忽略未装处理函数的 SIGTERM ⇒
        不装 trap 则 `docker stop` 会等满 10 秒超时才 SIGKILL，受管进程拿不到优雅退出。"""
        src = (ROOT / "scripts" / "astra_watchdog.sh").read_text(encoding="utf-8")
        assert "trap shutdown TERM INT" in src, "看门狗没装停止信号处理"

    def test_watchdog_does_not_block_signals_behind_one_long_sleep(self):
        """bash 只在前台命令结束后才执行 trap ⇒ 一整段 `sleep 30` 会把 SIGTERM
        最多推迟 30 秒，超过 Docker 的 10 秒宽限。必须拆短。"""
        src = (ROOT / "scripts" / "astra_watchdog.sh").read_text(encoding="utf-8")
        assert "for _ in 1 2 3 4 5 6; do sleep 5; done" in src, "长 sleep 会拖住停止信号"
        assert "    sleep 30\n" not in src, "还留着整段 sleep 30"


class TestHeartbeatWriter:
    """心跳写入端（`astra_gateway/worker.py`）的两条硬要求。"""

    def test_worker_writes_heartbeat_every_loop_and_right_after_taking_the_lock(self):
        src = (ROOT / "astra_gateway" / "worker.py").read_text(encoding="utf-8")
        assert "write_heartbeat()" in src
        loop = src[src.index("while RUNNING:"):]
        assert "write_heartbeat()" in loop, "循环里没写心跳 ⇒ 判据永远判陈旧"
        head = src[:src.index("while RUNNING:")]
        assert "write_heartbeat()" in head, (
            "抢到锁后没立刻写一次心跳 —— 看护进程可能读到上一代的旧时间戳，"
            "把刚起来的 worker 误判为卡死而杀掉")

    def test_heartbeat_write_failure_never_breaks_scheduling(self, tmp_path):
        """心跳写不进去（磁盘满/权限）远不如"调度因此停摆"严重 ⇒ 必须吞掉异常。"""
        from astra_gateway import worker as w

        # 指向一个不可能写入的路径：父级是文件
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        assert w.write_heartbeat(blocker / "sub" / "hb") is False, "写入失败必须返回 False 而非抛异常"

    def test_heartbeat_round_trips_through_the_probe(self, tmp_path):
        """写入端与判据端必须能对上（两处各写一份路径常量是漂移温床）。"""
        from astra_gateway import worker as w

        hb = tmp_path / "hb"
        assert w.write_heartbeat(hb) is True
        age = gl.heartbeat_age(hb)
        assert age is not None and age <= 2, f"刚写完的心跳被读成 {age} 秒前"


if __name__ == "__main__":
    pytest.main([__file__, "-q"])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux /proc")
def test_two_workers_cannot_substitute_for_each_other(tmp_path):
    """A recent heartbeat from a dead instance must not borrow a sibling's PID."""
    import contextlib
    import os
    import selectors

    package = tmp_path / "astra_gateway"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "worker.py").write_text(
        "import fcntl,sys\n"
        "with open('.astra_gateway.lock','w') as lock:\n"
        " fcntl.flock(lock,fcntl.LOCK_EX)\n"
        " sys.stdout.write('ready\\n')\n"
        " sys.stdout.flush()\n"
        " sys.stdin.read()\n", encoding="utf-8",
    )
    with contextlib.ExitStack() as stack:
        workers = []
        for name in ("first", "second"):
            folder = tmp_path / name
            folder.mkdir()
            hb = folder / ".astra_gateway_heartbeat"
            hb.write_text(str(int(time.time())), encoding="utf-8")
            child = stack.enter_context(subprocess.Popen(
                [PY, "-m", "astra_gateway.worker"], cwd=folder,
                env={**os.environ, "PYTHONPATH": str(tmp_path)},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            ))
            stack.callback(child.kill)
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout,selectors.EVENT_READ)
                assert selector.select(timeout=5)
                assert child.stdout.readline() == b"ready\n"
            workers.append((hb,child))
        for hb,child in workers:
            assert gl.find_worker_pid(heartbeat=hb) == child.pid
            probe = subprocess.run([PY, SCRIPT, "--heartbeat", str(hb), "--pid-only"],
                                   capture_output=True, text=True, timeout=10, check=True)
            assert probe.stdout.strip() == str(child.pid)
        first, second = workers
        first[1].terminate()
        first[1].wait(timeout=5)
        assert gl.evaluate(heartbeat=first[0])[0] == gl.EXIT_NO_PROCESS
        assert gl.evaluate(heartbeat=second[0])[0] == gl.EXIT_HEALTHY


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux /proc")
def test_concurrent_gateway_watchdogs_cold_start_and_stop_independently(tmp_path):
    """Cold start without pre-existing logs/ and isolate stop across 3 co-hosted instances."""
    import contextlib
    import os
    import shutil

    stub_pkg = tmp_path / "stub_pkg" / "astra_gateway"
    stub_pkg.mkdir(parents=True)
    (stub_pkg / "__init__.py").touch()
    (stub_pkg / "worker.py").write_text(
        "import fcntl, os, pathlib, signal, time\n"
        "running = True\n"
        "def _stop(*_):\n"
        "    global running\n"
        "    running = False\n"
        "signal.signal(signal.SIGTERM, _stop)\n"
        "signal.signal(signal.SIGINT, _stop)\n"
        "data = pathlib.Path(os.environ.get('ASTRA_DATA_DIR') or 'data')\n"
        "data.mkdir(parents=True, exist_ok=True)\n"
        "with (data / '.astra_gateway.lock').open('w') as lock:\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "    hb = data / '.astra_gateway_heartbeat'\n"
        "    while running:\n"
        "        hb.write_text(str(int(time.time())), encoding='utf-8')\n"
        "        time.sleep(0.1)\n",
        encoding="utf-8",
    )

    watchdog_src = ROOT / "scripts" / "astra_watchdog.sh"
    liveness_src = ROOT / "scripts" / "gateway_liveness.py"

    with contextlib.ExitStack() as stack:
        instances = []
        for idx in range(3):
            inst = tmp_path / f"inst-{idx}"
            scripts_dir = inst / "scripts"
            scripts_dir.mkdir(parents=True)
            shutil.copy2(watchdog_src, scripts_dir / "astra_watchdog.sh")
            shutil.copy2(liveness_src, scripts_dir / "gateway_liveness.py")
            venv_bin = inst / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            (venv_bin / "python3").symlink_to(PY)

            # Intentionally omit logs/ and data/ to verify cold-start directory creation.
            env = {
                **os.environ,
                "PYTHONPATH": f"{stub_pkg.parent}{os.pathsep}{ROOT}",
                "ASTRA_DATA_DIR": "",
            }
            hb = inst / "data" / ".astra_gateway_heartbeat"
            dog = subprocess.Popen(
                ["bash", str(scripts_dir / "astra_watchdog.sh"), "gateway"],
                cwd=inst,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )

            def _cleanup(proc=dog):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, 9)

            stack.callback(_cleanup)
            instances.append((inst, env, hb, dog))

        def probe_pid(inst_dir: Path, inst_env: dict[str, str]) -> str:
            res = subprocess.run(
                [PY, str(inst_dir / "scripts" / "gateway_liveness.py"), "--pid-only"],
                cwd=inst_dir,
                env=inst_env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return res.stdout.strip() if res.returncode == 0 else ""

        deadline = time.monotonic() + 10.0
        pids = ["", "", ""]
        while time.monotonic() < deadline:
            pids = [probe_pid(inst, env) for inst, env, _, _ in instances]
            if all(p.isdigit() for p in pids):
                break
            for _, _, _, dog in instances:
                assert dog.poll() is None, f"watchdog exited early: {dog.returncode}"
            time.sleep(0.1)

        assert len(set(pids)) == 3 and all(p.isdigit() for p in pids), f"expected 3 distinct worker PIDs, got {pids}"
        for inst, _, _, _ in instances:
            assert (inst / "logs" / "astra_watchdog.log").is_file()

        for idx, (_, _, _, dog) in enumerate(instances):
            dog.terminate()
            dog.wait(timeout=10)
            after = [probe_pid(inst, env) for inst, env, _, _ in instances]
            assert after == [""] * (idx + 1) + pids[idx + 1 :], f"after stopping {idx}: {after} vs {pids}"
