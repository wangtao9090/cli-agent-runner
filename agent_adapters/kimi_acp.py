"""通过 Kimi Code 原生 ACP 进程运行只读回合。"""
from __future__ import annotations

from pathlib import Path

if __package__:
    from .acp import AcpClient, AcpError, run_acp, worker_main
else:
    from acp import AcpClient, AcpError, run_acp, worker_main


class KimiClient(AcpClient):
    def handle_notification(self, method: str, params: dict) -> None:
        if self.collecting and method == "session/update" and params.get("sessionId") == self.session:
            update = params.get("update")
            if isinstance(update, dict):
                kind = update.get("sessionUpdate")
                if kind == "current_mode_update" and update.get("currentModeId") != "plan":
                    raise AcpError("Kimi Code ACP 离开了只读 Plan 模式")
                if kind == "config_option_update":
                    options = update.get("configOptions")
                    if isinstance(options, list) and any(
                        isinstance(row, dict) and row.get("id") == "mode" and row.get("currentValue") != "plan"
                        for row in options
                    ):
                        raise AcpError("Kimi Code ACP 离开了只读 Plan 模式")
        super().handle_notification(method, params)


def run(binary: str, model: str | None, effort: str | None, session: str | None, prompt: str) -> tuple[dict, int]:
    def turn(client: KimiClient) -> dict:
        initialized = client.initialize({
            # 要求服务把文件和终端操作转给本客户端；客户端只实际实现了工作目录文本读取。
            "fs": {"readTextFile": True, "writeTextFile": True},
            "terminal": True,
        })
        client.open_session(Path.cwd(), session, initialized.get("agentCapabilities") or {})
        client.configure("mode", "plan")
        if model is not None:
            client.configure("model", model)
        if effort is not None:
            client.configure("thinking", effort)
        return client.prompt(prompt)

    return run_acp([binary, "acp"], KimiClient, "Kimi Code", turn)


if __name__ == "__main__":
    raise SystemExit(worker_main(run, __doc__))
