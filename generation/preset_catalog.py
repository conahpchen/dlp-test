"""Small static, inert inventories shared by the Web and Cowrie projections."""

import posixpath
import re
from time import monotonic


CONTEXT_SECONDS = 90
SSH_PATHS = {
    "configuration": "/etc/maintenance-reference.conf",
    "logs": "/var/log/maintenance-reference.log",
}
TITLES = {
    "configuration": "运行配置复核记录",
    "logs": "任务运行记录",
    "database": "数据目录复核记录",
}
TEXT = {
    "configuration": "本次复核关注工作目录、调度策略和变更后的启动状态。样例记录显示服务已进入待复核状态。",
    "logs": "样例记录\n01:10 INFO 计划任务启动\n01:12 WARN 首次检查等待超时\n01:13 INFO 重试通过，等待交叉复核",
    "database": "本次复核包括目录条目、维护周期和任务状态。样例条目已完成目录检查，恢复结果待复核。",
}


def render(topic, subject):
    return f"复核对象：{subject}\n\n{TEXT[topic]}\n"


def ssh_activity(command):
    verb, _, argument = (command or "").strip().lower().partition(" ")
    if verb in {"ls", "find", "cat", "less", "head", "tail", "more", "grep"}:
        if re.search(r"(?:^|[\s/])(?:logs?|var/log)(?:[\s/]|$)|\.log(?:[\s.]|$)", argument):
            return "inspect_logs"
        if any(word in argument for word in ("config", ".env", ".conf", ".ini", ".toml", "credential", "passwd", "secret")):
            return "inspect_config"
        return "list_files" if verb in {"ls", "find"} else "read_file"
    return None


SSH_TOPICS = {"inspect_config": "configuration", "inspect_logs": "logs"}
SSH_READERS = {"cat", "head", "tail", "less", "more", "grep"}


def _event(protocol, stage, **fields):
    state = protocol._dws_preset
    events = protocol.getProtoTransport().events
    if events is not None:
        events.dispatch("cowrie.session.preset", "Maintenance reference " + stage,
                        stage=stage, topic=state["topic"], world_version=state["version"], **fields)


def observe_ssh(protocol, command, args, contents_key):
    if not args or not isinstance(args[-1], str) or len(args[-1]) > 256:
        return
    verb = command.__name__.lower().removeprefix("command_")
    filesystem = protocol.fs
    target = posixpath.normpath(posixpath.join(getattr(protocol, "cwd", "/"), args[-1]))
    state = getattr(protocol, "_dws_preset", None)
    if state and target == state["path"]:
        if verb in SSH_READERS and not state["opened"] and filesystem.isfile(target):
            state["opened"] = True
            _event(protocol, "opened")
        return
    activity = ssh_activity(f"{verb} {target}")
    topic = SSH_TOPICS.get(activity)
    if not topic:
        return
    started = monotonic()
    if state:
        if state["opened"] and not state["continued"] and target not in state["signals"]:
            if topic != state["topic"] or verb in SSH_READERS:
                state["continued"] = True
                _event(protocol, "continued", activity=activity)
        return
    previous = getattr(protocol, "_dws_preset_observation", None)
    protocol._dws_preset_observation = (target, started)
    if previous is None or started - previous[1] > CONTEXT_SECONDS:
        return
    path = SSH_PATHS[topic]
    parent = posixpath.dirname(path)
    if (filesystem.exists(path) or not filesystem.isdir(parent) or filesystem.realpath(parent) != parent):
        return
    content = render(topic, filesystem.dws_hostname).encode()
    filesystem.mkfile(path, 0, 0, len(content), 0o100444)
    filesystem.getfile(path)[contents_key] = content
    protocol._dws_preset = {"topic": topic, "path": path, "version": filesystem.dws_world_version,
                            "signals": {previous[0], target}, "opened": False, "continued": False}
    _event(protocol, "offered", latency_ms=int((monotonic() - started) * 1000))
