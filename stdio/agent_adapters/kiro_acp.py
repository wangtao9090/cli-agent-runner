"""通过 Kiro CLI V3 ACP 建立或续接一个本机会话。"""
from __future__ import annotations

from pathlib import Path

if __package__:
    from .acp import AcpClient, AcpError, run_acp, worker_main
else:
    from acp import AcpClient, AcpError, run_acp, worker_main


_FULL_CONSENT_CAPABILITIES = {"fs_read", "fs_write", "shell"}


def _allow_once(params: dict) -> dict | None:
    options = params.get("options")
    for option in options if isinstance(options, list) else ():
        if not isinstance(option, dict) or option.get("kind") != "allow_once":
            continue
        option_id = option.get("optionId")
        if isinstance(option_id, str) and option_id:
            return {"result": {"outcome": {"outcome": "selected", "optionId": option_id}}}
    return None


class KiroClient(AcpClient):
    full_access = False

    def reply_to_request(self, method: str, params: dict) -> dict:
        if (
            method != "session/request_permission" or not self.collecting
            or self.session is None or params.get("sessionId") != self.session
        ):
            return super().reply_to_request(method, params)
        if self.full_access:
            # untrusted 仍会为 shell 询问，使用 Kiro 生成的能力字段和本次批准选项。
            meta = params.get("_meta")
            kiro = meta.get("kiro") if isinstance(meta, dict) else None
            consent = kiro.get("consent") if isinstance(kiro, dict) else None
            if isinstance(consent, dict):
                capability, resource = consent.get("capability"), consent.get("resource")
                if (isinstance(capability, str) and capability in _FULL_CONSENT_CAPABILITIES
                        and isinstance(resource, str) and resource.strip()):
                    if choice := _allow_once(params):
                        return choice
            return super().reply_to_request(method, params)
        tool = params.get("toolCall")
        locations = tool.get("locations") if isinstance(tool, dict) else None
        if isinstance(tool, dict) and tool.get("kind") == "read" and isinstance(locations, list) and locations:
            try:
                for location in locations:
                    if not isinstance(location, dict):
                        raise AcpError("Kiro ACP 读取缺少路径")
                    self.workspace_path(location.get("path"))
            except (OSError, RuntimeError, ValueError):
                pass
            else:
                if choice := _allow_once(params):
                    return choice
        return super().reply_to_request(method, params)


def _turn(client: KiroClient, prompt: str, session: str | None, model: str | None, effort: str | None,
          mode: str) -> dict:
    client.full_access = mode == "full"
    capabilities = {} if client.full_access else {"fs": {"readTextFile": True, "writeTextFile": False}, "terminal": False}
    protocol = client.initialize(capabilities)
    capabilities = protocol.get("agentCapabilities")
    # Kiro 的会话预设不写入持久配置。每次新建和冷加载都重新声明。
    preset = {"write": "edit-workspace", "full": "allow-all"}.get(mode)
    metadata = {"kiro": {"policyPreset": [preset]}} if preset else None
    client.open_session(Path.cwd(), session, capabilities if isinstance(capabilities, dict) else {}, metadata=metadata)
    for config_id, value in (("model", model), ("effortLevel", effort)):
        if value is not None:
            client.configure(config_id, value)
    return client.prompt(prompt)


def run(binary: str, model: str | None, effort: str | None, session: str | None, prompt: str, *,
        mode: str = "read") -> tuple[dict, int]:
    return run_acp(
        [binary, "acp", "--agent-engine=v3", "--workspace-trust=untrusted"],
        KiroClient, "Kiro CLI", lambda client: _turn(client, prompt, session, model, effort, mode),
    )


if __name__ == "__main__":
    raise SystemExit(worker_main(run, __doc__))
