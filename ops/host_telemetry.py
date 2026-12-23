"""Fail-loud parser for Gaia host Docker/disk/git telemetry snapshots."""

from __future__ import annotations

from dataclasses import dataclass
import json
import sys
from typing import Any, Mapping, Sequence

REQUIRED_TOP_LEVEL_KEYS = (
    "collected_at",
    "docker_services",
    "aether_net_inspect",
    "disk_usage",
    "forge_commits_24h",
)


@dataclass(frozen=True)
class DiskMountUsage:
    mount: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    percent_used: float


@dataclass(frozen=True)
class ForgeCommit:
    repo: str
    sha: str
    subject: str
    author_date: str

    def format_line(self) -> str:
        short_sha = self.sha[:7]
        return f"[{self.repo}] {short_sha} {self.subject}".strip()


@dataclass(frozen=True)
class ServiceReplicaStatus:
    name: str
    replicas: str
    image: str
    current_replicas: int
    desired_replicas: int
    degraded: bool


@dataclass(frozen=True)
class IpamSummary:
    network: str
    subnet: str | None
    status: str
    degraded: bool
    ips_in_use: int | None
    dynamic_ips_available: int | None
    real_active_ips: int
    reserved_ips: int
    phantom_leaked_ips: int | None
    peers: int
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "subnet": self.subnet,
            "status": self.status,
            "degraded": self.degraded,
            "ips_in_use": self.ips_in_use,
            "dynamic_ips_available": self.dynamic_ips_available,
            "real_active_ips": self.real_active_ips,
            "reserved_ips": self.reserved_ips,
            "phantom_leaked_ips": self.phantom_leaked_ips,
            "peers": self.peers,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class HostTelemetrySnapshot:
    collected_at: str
    services: tuple[ServiceReplicaStatus, ...]
    ipam: IpamSummary
    disk_usage: tuple[DiskMountUsage, ...]
    forge_commits_24h: tuple[ForgeCommit, ...]

    @property
    def degraded_services(self) -> tuple[ServiceReplicaStatus, ...]:
        return tuple(svc for svc in self.services if svc.degraded)

    @property
    def healthy_count(self) -> int:
        return len(self.services) - len(self.degraded_services)

    def to_odin_telemetry_dict(self) -> dict[str, Any]:
        degraded = [
            {
                "name": svc.name,
                "replicas": svc.replicas,
                "image": svc.image,
                "task_state": "degraded",
                "task_error": f"{svc.current_replicas}/{svc.desired_replicas} replicas running",
            }
            for svc in self.degraded_services
        ]
        return {
            "swarm_total_services": len(self.services),
            "swarm_healthy_services": self.healthy_count,
            "swarm_degraded_services": degraded,
            "overlay_ipam": self.ipam.to_dict(),
        }


def _parse_replicas(replicas: str) -> tuple[int, int, bool]:
    pair = replicas.split(" ", 1)[0]
    if "/" not in pair:
        return 0, 0, False
    cur_raw, des_raw = pair.split("/", 1)
    try:
        cur = int(cur_raw)
        des = int(des_raw)
    except ValueError:
        return 0, 0, False
    return cur, des, cur < des


def _parse_single_service(item: Any) -> ServiceReplicaStatus:
    if isinstance(item, str) and "\t" in item:
        parts = item.split("\t")
        name = parts[0].strip()
        replicas = parts[1].strip() if len(parts) > 1 else ""
        image = parts[2].strip() if len(parts) > 2 else ""
    elif isinstance(item, Mapping):
        name = str(item.get("name") or item.get("Name") or "").strip()
        replicas = str(item.get("replicas") or item.get("Replicas") or "").strip()
        image = str(item.get("image") or item.get("Image") or "").strip()
    else:
        raise ValueError(f"Unsupported docker_services entry: {item!r}")
    if not name:
        raise ValueError(f"docker_services entry missing name: {item!r}")
    cur, des, degraded = _parse_replicas(replicas)
    return ServiceReplicaStatus(
        name=name,
        replicas=replicas,
        image=image,
        current_replicas=cur,
        desired_replicas=des,
        degraded=degraded,
    )


def parse_docker_services(raw_services: Any) -> tuple[ServiceReplicaStatus, ...]:
    if not isinstance(raw_services, list):
        raise ValueError("docker_services must be a list")
    return tuple(_parse_single_service(item) for item in raw_services)


def _collect_task_ips(tasks: Any) -> set[str]:
    if not isinstance(tasks, Sequence) or isinstance(tasks, (str, bytes)):
        return set()
    return {
        str(task.get("EndpointIP") or "").strip()
        for task in tasks
        if isinstance(task, Mapping) and str(task.get("EndpointIP") or "").strip()
    }


def _collect_service_ips(services: Any) -> set[str]:
    if not isinstance(services, Mapping):
        return set()
    ips: set[str] = set()
    for svc in services.values():
        if not isinstance(svc, Mapping):
            continue
        vip = str(svc.get("VIP") or "").strip()
        if vip:
            ips.add(vip)
        ips.update(_collect_task_ips(svc.get("Tasks")))
    return ips


def _collect_container_ips(containers: Any) -> set[str]:
    if not isinstance(containers, Mapping):
        return set()
    ips: set[str] = set()
    for cnt in containers.values():
        if isinstance(cnt, Mapping):
            ip_only = str(cnt.get("IPv4Address") or "").split("/", 1)[0].strip()
            if ip_only:
                ips.add(ip_only)
    return ips


def _ipam_error(network: str, reason: str) -> IpamSummary:
    return IpamSummary(
        network=network,
        subnet=None,
        status="ERROR",
        degraded=True,
        ips_in_use=None,
        dynamic_ips_available=None,
        real_active_ips=0,
        reserved_ips=0,
        phantom_leaked_ips=None,
        peers=0,
        reason=reason,
    )


def _sum_subnet_counters(subnets: Mapping[str, Any], network: str) -> tuple[str, int, int | None]:
    ipv4 = [(cidr, st) for cidr, st in subnets.items() if isinstance(st, Mapping) and ":" not in cidr]
    selected = ipv4 or [(cidr, st) for cidr, st in subnets.items() if isinstance(st, Mapping)]
    if not selected:
        raise ValueError(f"Missing subnet IPAM metrics for {network}")
    if any(st.get("IPsInUse") is None for _, st in selected):
        raise ValueError(f"Missing IPsInUse in Status.IPAM.Subnets for {network}")
    ips_in_use = sum(int(st["IPsInUse"]) for _, st in selected)
    has_all_free = all(st.get("DynamicIPsAvailable") is not None for _, st in selected)
    free_ips = sum(int(st["DynamicIPsAvailable"]) for _, st in selected) if has_all_free else None
    return ", ".join(cidr for cidr, _ in selected), ips_in_use, free_ips


def _build_ipam_reasons(
    free_ips: int | None,
    phantom: int,
    min_available: int,
    max_phantom_ips: int,
) -> str:
    reasons: list[str] = []
    if free_ips is not None and free_ips < min_available:
        reasons.append(f"DynamicIPsAvailable={free_ips} < {min_available}")
    if phantom > max_phantom_ips:
        reasons.append(f"phantom_leaked_ips={phantom} > {max_phantom_ips}")
    return "; ".join(reasons)


def _extract_ipam_subnets(aether_net_inspect: Any, network: str) -> tuple[str, Mapping[str, Any] | None, Mapping[str, Any] | None, str]:
    if not isinstance(aether_net_inspect, list) or not aether_net_inspect:
        return network, None, None, "aether_net_inspect must be a non-empty list"
    net_info = aether_net_inspect[0]
    if not isinstance(net_info, Mapping):
        return network, None, None, "aether_net_inspect[0] must be a mapping"
    net_name = str(net_info.get("Name") or network)
    status_block = net_info.get("Status")
    ipam_block = status_block.get("IPAM") if isinstance(status_block, Mapping) else None
    subnets = ipam_block.get("Subnets") if isinstance(ipam_block, Mapping) else None
    if not isinstance(subnets, Mapping) or not subnets:
        return net_name, None, None, f"Missing Status.IPAM.Subnets in inspect output for {net_name}"
    return net_name, net_info, subnets, ""


def parse_ipam_summary(
    aether_net_inspect: Any,
    network: str = "aether-net",
    min_available: int = 40,
    max_phantom_ips: int = 25,
) -> IpamSummary:
    net_name, net_info, subnets, err = _extract_ipam_subnets(aether_net_inspect, network)
    if err or net_info is None or subnets is None:
        return _ipam_error(net_name, err)
    try:
        subnet_label, in_use, free_ips = _sum_subnet_counters(subnets, net_name)
    except (TypeError, ValueError) as exc:
        return _ipam_error(net_name, str(exc))
    real_active = len(_collect_service_ips(net_info.get("Services")) | _collect_container_ips(net_info.get("Containers")))
    peers = len(net_info["Peers"]) if isinstance(net_info.get("Peers"), list) else 0
    reserved = 3 + max(0, peers - 1)
    phantom = max(0, in_use - real_active - reserved)
    reason = _build_ipam_reasons(free_ips, phantom, min_available, max_phantom_ips)
    return IpamSummary(
        network=net_name,
        subnet=subnet_label,
        status="FAIL" if reason else "PASS",
        degraded=bool(reason),
        ips_in_use=in_use,
        dynamic_ips_available=free_ips,
        real_active_ips=real_active,
        reserved_ips=reserved,
        phantom_leaked_ips=phantom,
        peers=peers,
        reason=reason,
    )


def parse_disk_usage(raw_disk: Any) -> tuple[DiskMountUsage, ...]:
    if not isinstance(raw_disk, list):
        raise ValueError("disk_usage must be a list")
    parsed: list[DiskMountUsage] = []
    for entry in raw_disk:
        if not isinstance(entry, Mapping) or not entry.get("mount"):
            raise ValueError(f"Invalid disk_usage entry: {entry!r}")
        parsed.append(
            DiskMountUsage(
                mount=str(entry["mount"]),
                total_bytes=int(entry.get("total_bytes", 0)),
                used_bytes=int(entry.get("used_bytes", 0)),
                free_bytes=int(entry.get("free_bytes", 0)),
                percent_used=float(entry.get("percent_used", 0.0)),
            )
        )
    return tuple(parsed)


def parse_forge_commits(raw_commits: Any) -> tuple[ForgeCommit, ...]:
    if not isinstance(raw_commits, list):
        raise ValueError("forge_commits_24h must be a list")
    commits: list[ForgeCommit] = []
    for entry in raw_commits:
        if not isinstance(entry, Mapping):
            raise ValueError(f"Invalid forge_commits_24h entry: {entry!r}")
        repo = str(entry.get("repo") or "").strip()
        sha = str(entry.get("sha") or "").strip()
        subject = str(entry.get("subject") or "").strip()
        if not repo or not sha:
            raise ValueError(f"forge_commits_24h entry missing repo or sha: {entry!r}")
        commits.append(
            ForgeCommit(
                repo=repo,
                sha=sha,
                subject=subject,
                author_date=str(entry.get("author_date") or "").strip(),
            )
        )
    return tuple(commits)


def parse_host_telemetry(raw_json: str) -> HostTelemetrySnapshot:
    if not raw_json or not raw_json.strip():
        raise ValueError("Host telemetry stdin payload is empty")
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed host telemetry JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("Host telemetry JSON root must be an object")
    missing = [key for key in REQUIRED_TOP_LEVEL_KEYS if key not in payload]
    if missing:
        raise ValueError(f"Host telemetry missing required keys: {', '.join(missing)}")
    collected_at = str(payload["collected_at"] or "").strip()
    if not collected_at:
        raise ValueError("Host telemetry collected_at must be non-empty")
    return HostTelemetrySnapshot(
        collected_at=collected_at,
        services=parse_docker_services(payload["docker_services"]),
        ipam=parse_ipam_summary(payload["aether_net_inspect"]),
        disk_usage=parse_disk_usage(payload["disk_usage"]),
        forge_commits_24h=parse_forge_commits(payload["forge_commits_24h"]),
    )


def read_host_telemetry_stdin() -> HostTelemetrySnapshot:
    return parse_host_telemetry(sys.stdin.read())


def render_disk_lines(disk_usage: Sequence[DiskMountUsage]) -> list[str]:
    if not disk_usage:
        return ["- **Disk Usage**: Telemetry unavailable."]
    lines: list[str] = []
    for entry in disk_usage:
        used_gb = entry.used_bytes / (1024**3)
        total_gb = entry.total_bytes / (1024**3)
        free_gb = entry.free_bytes / (1024**3)
        flag = " [ALERT]" if entry.percent_used >= 85.0 else ""
        lines.append(
            f"- **Disk `{entry.mount}`**: {used_gb:.1f}/{total_gb:.1f} GiB "
            f"({entry.percent_used:.1f}% used, {free_gb:.1f} GiB free){flag}"
        )
    return lines
