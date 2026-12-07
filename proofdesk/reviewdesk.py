"""The external review desk (外部复核台).

A separate post from the library (正文保管处).  It never reads the library's
state file; it only consumes signed envelopes from its own cabinet drawer:

* ``baseline_manifest`` — the original baseline, replayed into its own
  working tree (``review-tree/``), which keeps the untouched baseline under
  ``review-tree/baseline/``;
* ``review_grant`` — the author's scoped grant: authorized chapters and the
  retention period, both kept independently by the desk;
* ``collation_evidence`` — one signed partial proof per actual library
  decision (landed / rejected / pending-merge);
* ``review_checkpoint`` — the library's cumulative once-per-day coverage
  statement.

From these the desk answers three questions at its real review entry point:
view (查看), report missing items (报告缺项) and query history (回查历史).
Unpublished text (pending proposals, out-of-scope chapters) is never printed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .common import ensure_dir, now_iso, parse_iso, read_json, write_json_atomic
from .evidence import (
    BASELINE_KIND,
    CHECKPOINT_KIND,
    CONCLUSION_LANDED,
    CONCLUSION_PENDING,
    CONCLUSION_REJECTED,
    EVIDENCE_KIND,
    GRANT_KIND,
    canonical_digest,
    short_digest,
    text_digest,
)
from .library import TextConflictError, apply_replacements


class ReviewDesk:
    component = "review_desk"

    def __init__(self, root: str | Path, trust, cabinet, audit=None):
        self.root = Path(root)
        self.trust = trust
        self.cabinet = cabinet
        self.audit = audit
        self.state_path = self.root / "review-desk.json"
        self.tree_dir = self.root / "review-tree"
        self.state: dict[str, Any] = read_json(self.state_path, default=None) or {
            "schema": 1,
            "book_id": None,
            "title": None,
            "owner_id": None,
            "owner_name": None,
            "base_rev_id": None,
            "grants": [],
            "evidence": [],
            "checkpoints": [],
            "synced_days": [],
            "working_heads": {},
            "replay_status": {},
        }

    # ------------------------------------------------------------------
    # persistence helpers
    # ------------------------------------------------------------------
    def save(self) -> None:
        write_json_atomic(self.state_path, self.state)

    def _baseline_dir(self) -> Path:
        return ensure_dir(self.tree_dir / "baseline")

    def _baseline_texts(self) -> dict[str, str]:
        texts: dict[str, str] = {}
        baseline_dir = self.tree_dir / "baseline"
        if not baseline_dir.exists():
            return texts
        for path in sorted(baseline_dir.glob("*.txt")):
            texts[path.stem] = path.read_text(encoding="utf-8")
        return texts

    # ------------------------------------------------------------------
    # scope and retention (kept independently from the library)
    # ------------------------------------------------------------------
    @property
    def grant(self) -> dict[str, Any] | None:
        grants = self.state.get("grants", [])
        if not grants:
            return None
        return max(grants, key=lambda g: int(g.get("version", 0)))

    @property
    def scope(self) -> list[str]:
        grant = self.grant
        return list(grant.get("chapter_ids", [])) if grant else []

    @property
    def retention_until(self) -> str | None:
        grant = self.grant
        return grant.get("retention_until") if grant else None

    def retention_note(self) -> str:
        until = self.retention_until
        if not until:
            return "留档期限：尚未收到授权，无法出具结论"
        remaining = (parse_iso(until) - parse_iso(now_iso())).days
        if remaining < 0:
            return f"留档期限：至 {until}（已过期限，档案仅作历史核查）"
        return f"留档期限：至 {until}（剩余约 {remaining} 天）"

    # ------------------------------------------------------------------
    # ingest
    # ------------------------------------------------------------------
    def sync(self) -> dict[str, int]:
        """Take everything the library offered since the last sync."""
        counts = {"baseline": 0, "grant": 0, "evidence": 0, "checkpoint": 0, "ignored": 0}
        for envelope in self.cabinet.take_inbox(self.component):
            if not self.cabinet.verify_envelope(envelope):
                counts["ignored"] += 1
                continue
            kind = envelope.get("kind")
            body = envelope.get("body", {})
            if kind == BASELINE_KIND and self._ingest_baseline(body):
                counts["baseline"] += 1
            elif kind == GRANT_KIND and self._ingest_grant(body):
                counts["grant"] += 1
            elif kind == EVIDENCE_KIND and self._ingest_evidence(body):
                counts["evidence"] += 1
            elif kind == CHECKPOINT_KIND and self._ingest_checkpoint(body):
                counts["checkpoint"] += 1
            else:
                counts["ignored"] += 1
        self._replay()
        self.save()
        if self.audit and any(counts[k] for k in ("baseline", "grant", "evidence", "checkpoint")):
            self.audit.record("review_desk", "synced", **counts)
        return counts

    def _ingest_baseline(self, manifest: dict[str, Any]) -> bool:
        if not self.trust.verify(manifest):
            return False
        self.state["book_id"] = manifest.get("book_id")
        self.state["title"] = manifest.get("title")
        self.state["owner_id"] = manifest.get("owner_id")
        self.state["owner_name"] = manifest.get("owner_name")
        self.state["base_rev_id"] = manifest.get("base_rev_id")
        baseline_dir = self._baseline_dir()
        for chapter in manifest.get("chapters", []):
            cid = chapter["id"]
            text = chapter["text"]
            if text_digest(text) != chapter.get("text_sha256"):
                continue
            (baseline_dir / f"{cid}.txt").write_text(text, encoding="utf-8")
            ensure_dir(self.tree_dir)
            current = self.tree_dir / f"{cid}.txt"
            if not current.exists():
                current.write_text(text, encoding="utf-8")
            self.state["working_heads"][cid] = manifest.get("base_rev_id")
        return True

    def _ingest_grant(self, grant: dict[str, Any]) -> bool:
        if not self.trust.verify(grant):
            return False
        if grant.get("book_id") != self.state.get("book_id"):
            return False
        if grant.get("issuer") != self.state.get("owner_id"):
            return False
        if any(g.get("id") == grant.get("id") for g in self.state["grants"]):
            return False
        self.state["grants"].append(grant)
        return True

    def _ingest_evidence(self, record: dict[str, Any]) -> bool:
        if not self.trust.verify(record):
            return False
        if record.get("book_id") != self.state.get("book_id"):
            return False
        if any(e.get("id") == record.get("id") for e in self.state["evidence"]):
            return False
        self.state["evidence"].append(record)
        self.state["evidence"].sort(key=lambda e: int(e.get("seq", 0)))
        return True

    def _ingest_checkpoint(self, checkpoint: dict[str, Any]) -> bool:
        if not self.trust.verify(checkpoint):
            return False
        if checkpoint.get("book_id") != self.state.get("book_id"):
            return False
        if any(c.get("id") == checkpoint.get("id") for c in self.state["checkpoints"]):
            return False
        self.state["checkpoints"].append(checkpoint)
        self.state["checkpoints"].sort(key=lambda c: int(c.get("seq", 0)))
        day = checkpoint.get("day")
        if day and day not in self.state["synced_days"]:
            self.state["synced_days"].append(day)
        return True

    # ------------------------------------------------------------------
    # independent replay over the working tree
    # ------------------------------------------------------------------
    def _replay(self) -> None:
        tree = self._baseline_texts()
        heads = {cid: self.state.get("base_rev_id") for cid in tree}
        status: dict[str, str | None] = {}
        for record in sorted(self.state["evidence"], key=lambda e: int(e.get("seq", 0))):
            evid = record["id"]
            if record.get("conclusion") != CONCLUSION_LANDED:
                status[evid] = None
                continue
            cid = record.get("chapter_id")
            before_after = record.get("before_after") or {}
            if cid not in tree:
                status[evid] = "no_baseline"
                continue
            if text_digest(tree[cid]) != before_after.get("text_before_sha256"):
                status[evid] = "chain_broken"
                continue
            try:
                new_text = apply_replacements(tree[cid], before_after.get("replacements", []))
            except TextConflictError:
                status[evid] = "replay_conflict"
                continue
            if text_digest(new_text) != before_after.get("text_after_sha256"):
                status[evid] = "digest_mismatch"
                continue
            tree[cid] = new_text
            heads[cid] = record.get("head_rev_id")
            status[evid] = "ok"
        ensure_dir(self.tree_dir)
        for cid, text in tree.items():
            (self.tree_dir / f"{cid}.txt").write_text(text, encoding="utf-8")
        self.state["working_heads"] = heads
        self.state["replay_status"] = status

    # ------------------------------------------------------------------
    # verification views used by the reports and by tests
    # ------------------------------------------------------------------
    def verify_all(self) -> dict[str, Any]:
        """Re-verify every stored fact right now (safe across restarts)."""
        evidence = {}
        for record in self.state["evidence"]:
            evidence[record["id"]] = {
                "signature": self.trust.verify(record),
                "replay": self.state["replay_status"].get(record["id"]),
                "conclusion": record.get("conclusion"),
                "chapter_id": record.get("chapter_id"),
            }
        checkpoints = {
            cp["id"]: self.trust.verify(cp) for cp in self.state["checkpoints"]
        }
        received_ids = {e["id"] for e in self.state["evidence"]}
        referenced = [
            item["id"]
            for cp in self.state["checkpoints"]
            for item in cp.get("evidence", [])
        ]
        seqs = sorted(int(e.get("seq", 0)) for e in self.state["evidence"])
        seq_gaps = [
            f"evi-{n:04d}"
            for n in range(seqs[0], seqs[-1] + 1)
            if n not in seqs
        ] if seqs else []
        return {
            "evidence": evidence,
            "checkpoints": checkpoints,
            "missing_evidence": [eid for eid in referenced if eid not in received_ids],
            "seq_gaps": seq_gaps,
            "working_heads": dict(self.state["working_heads"]),
            "checkpoint_heads": (
                self.state["checkpoints"][-1].get("chapter_heads", {})
                if self.state["checkpoints"]
                else {}
            ),
        }

    def _receipt_map(self) -> dict[str, dict[str, Any]]:
        """Latest conclusion per receipt, from evidence alone."""
        receipts: dict[str, dict[str, Any]] = {}
        for record in sorted(self.state["evidence"], key=lambda e: int(e.get("seq", 0))):
            receipts[record["receipt_id"]] = {
                "conclusion": record.get("conclusion"),
                "head_rev_id": record.get("head_rev_id"),
                "merge_id": record.get("merge_id"),
                "chapter_id": record.get("chapter_id"),
                "evidence_id": record["id"],
            }
        return receipts

    def _delayed_judgments(self) -> list[dict[str, Any]]:
        """Pending merges with no later landed evidence for the same merge."""
        landed_merges = {
            e.get("merge_id")
            for e in self.state["evidence"]
            if e.get("conclusion") == CONCLUSION_LANDED and e.get("merge_id")
        }
        delayed = []
        for record in self.state["evidence"]:
            if (
                record.get("conclusion") == CONCLUSION_PENDING
                and record.get("merge_id") not in landed_merges
            ):
                delayed.append(record)
        return delayed

    @staticmethod
    def _is_agent_submission(record: dict[str, Any]) -> bool:
        return bool(record.get("submitted_on_behalf")) and record.get("mode") in (
            "portable_pass",
            "hosted_station",
        )

    # ------------------------------------------------------------------
    # review entry point: view
    # ------------------------------------------------------------------
    def view_text(self) -> str:
        if not self.state.get("book_id") or not self.grant:
            return "复核台尚未收到书库基线或作者授权，不能出具任何结论。"
        scope = self.scope
        verify = self.verify_all()
        latest_cp = self.state["checkpoints"][-1] if self.state["checkpoints"] else None
        lines = [
            f"外部复核台视图（独立档案，不出自书库正文库）：《{self.state['title']}》",
            "=" * 72,
            f"授权章节范围：{'、'.join(scope) or '（空）'}"
            f"（依据 {self.grant['id']} v{self.grant.get('version')}，签发人 {self.grant.get('issuer_name')}）",
            self.retention_note(),
            f"最新检查点：{latest_cp['id'] if latest_cp else '（无）'}"
            f"{('（' + latest_cp['day'] + '）') if latest_cp else ''}；"
            f"工作树基线：{self.state.get('base_rev_id')}（review-tree/baseline/ 保留原版）",
            "",
            "一、确被采纳的改动（证据签名已验，并与本台基线重放一致）",
        ]
        landed_out_of_scope = 0
        for record in self.state["evidence"]:
            if record.get("conclusion") != CONCLUSION_LANDED:
                continue
            if record.get("chapter_id") not in scope:
                landed_out_of_scope += 1
                continue
            operator = record.get("actual_operator") or {}
            author = record.get("represented_author") or {}
            replay = verify["evidence"][record["id"]]["replay"]
            mark = "✓" if replay == "ok" else f"✗({replay})"
            lines.append(
                f"  {record['head_rev_id']} {record['chapter_id']} ← 回执 {record['receipt_id']}"
                f"（证据 {record['id']}，重放{mark}）"
            )
            lines.append(
                f"    真实经办人：{operator.get('name')}（{operator.get('id')}）；"
                f"所代表作者：{author.get('name')}；方式 {record.get('mode')}"
            )
            if self._is_agent_submission(record):
                lines.append("    标记：代办落稿 —— 经代理人替别人提交且确被采纳")
            if record.get("proposed_by"):
                lines.append(
                    f"    合并来源：原建议人 {record['proposed_by'].get('name')}，"
                    f"由 {operator.get('name')} 裁决落稿（{record.get('merge_id')}）"
                )
            before_after = record.get("before_after") or {}
            lines.append(
                f"    前后关系：{record.get('base_rev_id')} → {record.get('head_rev_id')}；"
                f"正文摘要 {short_digest(before_after.get('text_before_sha256'))}… → "
                f"{short_digest(before_after.get('text_after_sha256'))}…"
            )
            lines.append(f"    改字：{before_after.get('replacements')}")
        if landed_out_of_scope:
            lines.append(f"  （另有 {landed_out_of_scope} 条已落证据超出当前授权范围，不予展示）")
        if not any(
            e.get("conclusion") == CONCLUSION_LANDED and e.get("chapter_id") in scope
            for e in self.state["evidence"]
        ):
            lines.append("  （授权范围内暂无已落稿证据）")

        lines.append("")
        lines.append("二、仍待合并的申请（未落稿；拟改文字不予输出）")
        delayed = [e for e in self._delayed_judgments() if e.get("chapter_id") in scope]
        for record in delayed:
            lines.append(
                f"  {record['merge_id']} {record['chapter_id']} ← 回执 {record['receipt_id']}；"
                f"原因 {','.join(record.get('reason_codes') or [])}"
            )
            if record.get("station_receipt_id"):
                lines.append(
                    f"    注意：编辑站托管受理凭条 {record['station_receipt_id']} 仅表示受理，"
                    "不等于改版生效"
                )
        if not delayed:
            lines.append("  （无）")

        lines.append("")
        lines.append("三、被书库拒绝的送件")
        rejected = [
            e for e in self.state["evidence"]
            if e.get("conclusion") == CONCLUSION_REJECTED and e.get("chapter_id") in scope
        ]
        for record in rejected:
            lines.append(
                f"  回执 {record['receipt_id']} {record['chapter_id']}："
                f"{record.get('reason_code')}（{record.get('reason')}）"
            )
        if not rejected:
            lines.append("  （无）")

        lines.append("")
        lines.append("四、回执对照（哪些回执对应已落下的内容）")
        for receipt_id, info in self._receipt_map().items():
            if info["chapter_id"] not in scope:
                continue
            if info["conclusion"] == CONCLUSION_LANDED:
                via = f"，经待合并 {info['merge_id']}" if info.get("merge_id") else ""
                lines.append(f"  {receipt_id} → {info['head_rev_id']}（已落稿{via}）")
            elif info["conclusion"] == CONCLUSION_PENDING:
                lines.append(f"  {receipt_id} → {info['merge_id']}（仍待合并，未生效）")
            else:
                lines.append(f"  {receipt_id} → 已拒绝")

        lines.append("")
        lines.append("五、覆盖与延迟说明")
        notes = self._coverage_notes(verify)
        lines.extend(f"  {note}" for note in notes)
        return "\n".join(lines)

    def _coverage_notes(self, verify: dict[str, Any]) -> list[str]:
        notes: list[str] = []
        for record in self._delayed_judgments():
            if record.get("chapter_id") not in self.scope:
                continue
            notes.append(
                f"{record['chapter_id']} 的生效判断尚未到达：{record['merge_id']} 仍待裁决"
                "（延迟判断，暂缺不等于落稿）"
            )
        for cid in self.scope:
            head = verify["working_heads"].get(cid)
            if head and head == self.state.get("base_rev_id"):
                notes.append(f"{cid} 自基线以来无已落稿改动")
        if verify["missing_evidence"]:
            notes.append(
                "覆盖欠缺：检查点列有但本台尚未收到的证据 "
                + "、".join(verify["missing_evidence"])
            )
        if not notes:
            notes.append("授权范围内已收材料与最新检查点一致，无覆盖欠缺")
        return notes

    # ------------------------------------------------------------------
    # review entry point: report missing items
    # ------------------------------------------------------------------
    def missing_text(self) -> str:
        if not self.state.get("book_id"):
            return "复核台尚未收到书库基线，无法核对缺项。"
        verify = self.verify_all()
        latest_cp = self.state["checkpoints"][-1] if self.state["checkpoints"] else None
        lines = [
            f"缺项报告（依据本台已收材料，截至 "
            f"{latest_cp['id'] + ' / ' + latest_cp['day'] if latest_cp else '尚无检查点'}）",
            "=" * 72,
        ]
        problems = 0
        for eid in verify["missing_evidence"]:
            problems += 1
            lines.append(f"- 覆盖欠缺：检查点列有证据 {eid}，本台尚未收到该证据")
        for gap in verify["seq_gaps"]:
            problems += 1
            lines.append(f"- 证据序列缺口：{gap} 未到达本台")
        for cid in self.scope:
            cp_head = verify["checkpoint_heads"].get(cid)
            my_head = verify["working_heads"].get(cid)
            if cp_head and my_head and cp_head != my_head:
                problems += 1
                lines.append(
                    f"- 覆盖欠缺：{cid} 检查点现稿为 {cp_head}，本台仅能核到 {my_head}"
                )
        for record in self._delayed_judgments():
            if record.get("chapter_id") not in self.scope:
                continue
            problems += 1
            lines.append(
                f"- 延迟判断：{record['merge_id']}（{record['chapter_id']}，"
                f"回执 {record['receipt_id']}）书库仍挂起，生效判断需待后续同步；"
                "暂缺材料不得宣称为实际落稿"
            )
        if problems == 0:
            lines.append("- 本台已收材料与最新检查点一致，无缺项、无延迟判断")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # review entry point: query history / reopen old versions
    # ------------------------------------------------------------------
    def history_text(
        self,
        *,
        receipt_id: str | None = None,
        chapter_id: str | None = None,
    ) -> str:
        verify = self.verify_all()
        lines = ["已收证据（按序，签名现验）："]
        scope = self.scope
        shown = 0
        for record in self.state["evidence"]:
            if receipt_id and record.get("receipt_id") != receipt_id:
                continue
            if chapter_id and record.get("chapter_id") != chapter_id:
                continue
            shown += 1
            check = verify["evidence"][record["id"]]
            sig = "✓签名" if check["signature"] else "✗签名"
            replay = check["replay"]
            replay_mark = "✓重放" if replay == "ok" else ("——" if replay is None else f"✗{replay}")
            operator = (record.get("actual_operator") or {}).get("name", "?")
            if record.get("chapter_id") not in scope:
                lines.append(
                    f"  {record['id']} {sig} {record['receipt_id']} "
                    f"{record['chapter_id']} {record['conclusion']}（超出当前复核范围，不展示正文）"
                )
                continue
            behalf = "（代办）" if self._is_agent_submission(record) else ""
            if record.get("conclusion") == CONCLUSION_PENDING:
                subject = record.get("merge_id") or ""
            elif record.get("conclusion") == CONCLUSION_LANDED:
                subject = record.get("head_rev_id") or ""
            else:
                subject = record.get("reason_code") or ""
            lines.append(
                f"  {record['id']} {sig} {replay_mark} {record['receipt_id']} "
                f"{record['chapter_id']} {record['conclusion']} "
                f"{subject} 经办 {operator}{behalf}"
            )
        if not shown:
            lines.append("  （无匹配证据）")
        lines.append("检查点：")
        for cp in self.state["checkpoints"]:
            sig = "✓签名" if verify["checkpoints"][cp["id"]] else "✗签名"
            lines.append(f"  {cp['id']}（{cp['day']}）{sig} 覆盖证据 {len(cp.get('evidence', []))} 条")
        if not self.state["checkpoints"]:
            lines.append("  （无）")
        return "\n".join(lines)

    def reopen_revision(self, rev_id: str) -> dict[str, Any]:
        """Reopen an old landed version and re-verify the facts behind it."""
        target = next(
            (
                e for e in self.state["evidence"]
                if e.get("conclusion") == CONCLUSION_LANDED and e.get("head_rev_id") == rev_id
            ),
            None,
        )
        if target is None:
            return {"ok": False, "reason": f"本台未收到 {rev_id} 的落稿证据，不能宣称其存在"}
        cid = target["chapter_id"]
        baseline = self._baseline_texts().get(cid)
        if baseline is None:
            return {"ok": False, "reason": f"缺少 {cid} 基线，无法重开"}
        text = baseline
        verified: list[str] = []
        for record in sorted(self.state["evidence"], key=lambda e: int(e.get("seq", 0))):
            if record.get("chapter_id") != cid or record.get("conclusion") != CONCLUSION_LANDED:
                continue
            if int(record.get("seq", 0)) > int(target.get("seq", 0)):
                break
            if not self.trust.verify(record):
                return {"ok": False, "reason": f"证据 {record['id']} 签名复验失败"}
            before_after = record.get("before_after") or {}
            if text_digest(text) != before_after.get("text_before_sha256"):
                return {"ok": False, "reason": f"证据 {record['id']} 的前置摘要与重放不一致"}
            text = apply_replacements(text, before_after.get("replacements", []))
            if text_digest(text) != before_after.get("text_after_sha256"):
                return {"ok": False, "reason": f"证据 {record['id']} 的落稿摘要与重放不一致"}
            verified.append(record["id"])
        in_scope = cid in self.scope
        return {
            "ok": True,
            "rev_id": rev_id,
            "chapter_id": cid,
            "verified_evidence": verified,
            "in_scope": in_scope,
            "text": text if in_scope else None,
            "note": (
                "旧版本重开核查通过"
                if in_scope
                else "该章已超出当前授权范围：仅核验签名与摘要，不输出正文"
            ),
        }
