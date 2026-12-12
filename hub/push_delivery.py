"""Ordered delivery, per-destination journaling and read-only retry reconciliation.

A verification pass may read independent mirrors in parallel. Writes always run
sequentially under the caller's project lock, after persisting each attempt.
"""
from __future__ import annotations

from . import push_preview
from .errors import HubError


_DESTINATION_LABELS = {
    "at_target": "已到达目标提交，跳过推送", "pending": "待推送", "pushed": "推送成功",
    "rejected": "推送被拒", "unknown": "结果待确认", "changed": "预演状态已变化",
    "not_attempted": "本次未推送",
}


def format_destinations(rows: list[dict]) -> str:
    lines = []
    for row in rows:
        label = (f"响应中断，已只读核实目标提交 {row['remoteTip'][:12]}" if row.get("verifiedAfterDisconnect")
                 else _DESTINATION_LABELS[row["status"]])
        if row.get("lastPushStatus") and row["status"] == "at_target":
            label = "已只读核实远端收到"
        if row.get("lastPushStatus") == "not_attempted" and row["status"] != "not_attempted":
            label += "（上次未推送）"
        line = f"  {row['url']}  {label}"
        if row["status"] == "changed" and "previewTip" in row and "remoteTip" in row:
            before = (row["previewTip"] or "分支不存在")[:12]
            now = (row["remoteTip"] or "分支不存在")[:12]
            line += f"  预演时 {before}，当前 {now}"
        if row.get("error"):
            line += f"  {row['error']}"
        lines.append(line)
    return "\n".join(lines)


def read_destinations(path: str, urls: list[str], context: dict, expected: list | None,
                      *, recovering: bool = False, timeout: float | None = None) -> list[dict]:
    from .remote_state import read_tips

    ref = "refs/heads/" + context["target"]
    observations = read_tips(path, urls, ref, timeout=timeout)
    rows = []
    for index, url in enumerate(urls):
        row = {"url": context["pushUrls"][index], "status": "unknown"}
        if expected is not None:
            row["previewTip"] = expected[index]
        rows.append(row)
        tip, error = observations[url]
        if error:
            row["error"] = error
            continue
        row["remoteTip"] = tip
        row["status"] = "at_target" if tip == context["sha"] else "pending"
        if expected is not None and tip != expected[index] and not (recovering and tip == context["sha"]):
            row["status"] = "changed"
    return rows


def destination_error(error: HubError, rows: list[dict], *, attempted_preview: dict | None = None) -> HubError:
    from . import core

    if error.details.get("code") == "preview_stale" and not error.details.get("dryRun"):
        rows = [{**row, "status": "not_attempted"} if row["status"] == "pending" else row for row in rows]
    if attempted_preview and len(rows) > 1:
        delivery = {"destinations": rows, "code": error.details["code"], "hint": error.details.get("hint") or str(error)}
        if delivery["code"] == "preview_stale":
            # Keep only public fields from the original observation. A hook may
            # change the URL list or local HEAD after an earlier mirror received.
            for key in ("changes", "previewUrls", "pushUrls", "previewSha", "sha"):
                if key in error.details:
                    delivery[key] = error.details[key]
        core._set_push_attempt(attempted_preview, attempted=True, delivery=delivery, failure=error.details["code"],
                               transport_retried=error.details.get("transportRetried"))
    return HubError(f"{error}\n{format_destinations(rows)}", **{**error.details, "destinations": rows})


def recorded_conflict(delivery: dict, context: dict) -> HubError:
    from . import core

    fields = {k: delivery[k] for k in ("previewUrls", "pushUrls", "previewSha", "sha") if k in delivery}
    return core._stale_preview(delivery.get("changes") or ["remote_tip"], {**context, **fields})


def reconcile(path: str, urls: list[str], saved: dict, context: dict) -> bool:
    from . import core

    rows = core._read_destinations(path, urls, context, saved["tips"], recovering=True)
    delivery = saved.get("delivery", {})
    for row, prior in zip(rows, delivery.get("destinations", [])):
        row["lastPushStatus"] = prior.get("lastPushStatus", prior["status"])
        confirmed = (prior.get("lastConfirmedTip") == saved["sha"] or prior["status"] in ("pushed", "at_target")
                     or row["lastPushStatus"] in ("pushed", "at_target"))
        # A mirror can return to its pre-push tip after it acknowledged the write.
        # Preserve both observations, including across a retry where the mirror is offline.
        if confirmed or row["status"] == "at_target":
            row["lastConfirmedTip"] = saved["sha"]
        if confirmed and "remoteTip" in row and row["remoteTip"] != saved["sha"]:
            row.update(status="changed", error=f"该地址曾确认收到 {saved['sha'][:12]}，现已离开该提交。")
    if rows and all(r["status"] == "at_target" for r in rows):
        context["destinations"] = rows
        return True
    tips = [r.get("remoteTip") for r in rows]
    if delivery.get("code") == "preview_stale" or any(r["status"] == "changed" for r in rows):
        raise destination_error(recorded_conflict(delivery, {**context, "remoteTips": tips}), rows,
                                attempted_preview=saved)
    if any(r["status"] == "unknown" for r in rows):
        raise destination_error(HubError("上次推送结果待确认，请恢复访问后用原预演编号重试。",
                                          code="push_outcome_unknown", **context), rows, attempted_preview=saved)
    if tips == saved["tips"]:
        return False
    hint = "请重新预演，再用新编号补推剩余地址。"
    error = HubError(f"经只读核对，部分地址已达到预演提交 {saved['sha'][:12]}。本次没有推送。{hint}",
                     code="push_partially_applied", hint=hint, remoteTips=tips, **context)
    raise destination_error(error, rows, attempted_preview=saved)


def _check_destinations(path: str, urls: list[str], context: dict, expected: list | None) -> list[dict]:
    from . import core

    rows = core._read_destinations(path, urls, context, expected)
    if any(row["status"] == "changed" for row in rows):
        raise destination_error(core._stale_preview(["remote_tip"], context), rows)
    if any(row["status"] == "unknown" for row in rows):
        raise destination_error(HubError("无法核对所有推送地址，请恢复读取权限或连接后重试。本次没有推送。",
                                          code="push_outcome_unknown", **context), rows)
    return rows


def push_multiple(path: str, urls: list[str], context: dict, saved: dict | None,
                  lock_fd: int) -> tuple[bool, list]:
    from . import core

    configured_hashes = [push_preview.url_hash(url) for url in urls]
    expected = saved["tips"] if saved else None
    rows = _check_destinations(path, urls, context, expected)
    tips = [row["remoteTip"] for row in rows]
    first_index = {}
    for i, url in enumerate(urls):
        first_index.setdefault(url, i)
    pending = [i for i in first_index.values() if rows[i]["status"] == "pending"]
    remote = context["remote"]
    configs = {}
    for i in pending:
        # Keep the real remote name, transport settings and hook arguments, but replace its URL
        # list for just this Git process. Verify the effective destination before any transfer.
        key = f"remote.{remote}.pushurl"
        config = ["-c", key + "=", "-c", key + "=" + urls[i]]
        effective = core.git(path, *config, "remote", "get-url", "--push", "--all", "--", remote).splitlines()
        if effective != [urls[i]]:
            rows[i].update(status="unknown", error="Git 未能单独选中此推送地址")
            raise destination_error(HubError("无法将此 Git 推送限定到单个地址，请检查 Git 版本和 URL 重写配置。",
                                              code="push_url_selection_failed", **context), rows)
        configs[i] = config

    # Validate every pending destination before writing to the first. Skipped destinations
    # have only their target ref read; neither receive-pack nor pre-push runs for them.
    passes = [True, False] if saved else [context["dryRun"]]
    for simulate in passes:
        failures = []
        if not simulate and saved and pending:
            # A skipped mirror or an earlier checked candidate may have moved during the dry runs.
            rows = _check_destinations(path, urls, context, expected)
        for i in pending:
            row = rows[i]
            if not simulate and saved:
                # Journal before Git can write. After a crash only the active address is uncertain.
                progress = []
                for url in urls:
                    index = first_index[url]
                    item = rows[index].copy()
                    if index == i:
                        item.update(status="unknown")
                        item.pop("remoteTip", None)
                    elif item["status"] == "pending":
                        item["status"] = "not_attempted"
                    progress.append(item)
                core._set_push_attempt(saved, attempted=True, delivery={"destinations": progress},
                                  start_source=context["source"] if i == pending[0] else None)
            try:
                up_to_date, observed = core._send_push(path, urls[i], context, simulate=simulate, guarded=True,
                                                       expected=None if simulate and not saved else [tips[i]],
                                                       config=configs[i], lock_fd=None if simulate else lock_fd,
                                                       configured_hashes=configured_hashes)
            except HubError as exc:
                code = exc.details.get("code")
                status = "rejected" if code in ("push_rejected", "non_fast_forward") else "unknown"
                if code == "preview_stale":
                    status = "changed"
                row.update(status=status, error=str(exc))
                # A ref race may surface as a generic refusal or a lost acknowledgement.
                uncertain = code == "push_outcome_unknown"
                check_failed_write = not simulate and (code == "push_rejected" or uncertain)
                stop = status == "changed" or uncertain
                if check_failed_write or (stop and "remote_tip" in exc.details.get("changes", ())):
                    selected = {**context, "pushUrls": [row["url"]]}
                    latest, = core._read_destinations(path, [urls[i]], selected, [tips[i]], recovering=uncertain)
                    row.pop("remoteTip", None)
                    if "remoteTip" in latest:
                        row["remoteTip"] = latest["remoteTip"]
                        if uncertain and latest["status"] == "at_target":
                            row.update(status="at_target", verifiedAfterDisconnect=True)
                            row.pop("error", None)
                        elif check_failed_write and latest["status"] == "changed":
                            row["status"] = "changed"
                            # Keep Git's diagnostic; the new group-level retry advice supersedes the old one.
                            row["error"] = str(exc).partition("\n")[2]
                            exc = core._stale_preview(["remote_tip"], context)
                            stop = True
                    else:
                        row["error"] += " " + latest["error"]
                        stop = True
                elif status in ("unknown", "changed") and not simulate:
                    row.pop("remoteTip", None)
                failures.append(exc)
                if stop:
                    break
            else:
                if simulate and not saved:
                    tips[i] = observed
                    row.update(status="at_target" if up_to_date else "pending", remoteTip=observed)
                elif not simulate:
                    row.update(status="at_target" if up_to_date else "pushed", remoteTip=context["sha"])
        for i, url in enumerate(urls):
            source = first_index[url]
            if i != source:
                rows[i] = rows[source].copy()
                tips[i] = tips[source]
                if rows[i]["status"] == "pushed":
                    rows[i]["status"] = "at_target"
        # The last reply can be lost after every destination already reached the requested SHA.
        if failures and not all(r["status"] in ("pushed", "at_target") for r in rows):
            if not simulate:
                for row in rows:
                    if row["status"] == "pending":
                        row["status"] = "not_attempted"
            error = failures[-1]
            if error.details.get("code") == "preview_stale":
                if saved and not simulate and not any(r["status"] in ("pushed", "unknown") or
                                                      r.get("verifiedAfterDisconnect") for r in rows):
                    core._set_push_attempt(saved, attempted=False, failure="preview_stale")
                    raise destination_error(error, rows)
            elif not simulate and any(r["status"] == "unknown" for r in rows):
                hint = ("部分推送结果待确认，请恢复访问后用原预演编号重试，Hub 会先只读核对各地址。"
                        if saved else "部分推送结果待确认，请先核对各地址的目标分支。")
                error = HubError(hint, code="push_outcome_unknown", hint=hint, **context)
            elif not simulate and any(r["status"] in ("at_target", "pushed") for r in rows):
                hint = "部分地址已达到目标提交，本次推送已停止。请核对各地址后重新预演，补推剩余地址。"
                error = HubError(hint, code="push_partially_applied", hint=hint, **context)
            raise destination_error(error, rows, attempted_preview=saved if not simulate else None)
    context["destinations"] = rows
    return all(r["status"] == "at_target" and not r.get("verifiedAfterDisconnect") for r in rows), tips
