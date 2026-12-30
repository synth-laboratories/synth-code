"use strict";

// Chautauqua Lite (local) verification UI: statement lock, adversarial checks, and weakest-dependency floor.
const NotebookChautauqua = (() => {
  const KINDS = [
    ["non_degenerate_witness", "Non-degenerate witness"],
    ["small_cases", "Small cases"],
    ["dropped_hypothesis", "Dropped hypothesis"],
    ["planted_error", "Planted error"],
  ];
  const OUTCOMES = [
    ["passed", "Passed"],
    ["failed", "Failed"],
    ["inconclusive", "Inconclusive"],
  ];
  const FLOOR_LABELS = {
    missing_or_unread: ["Missing / unread", "bad"],
    statement_drifted: ["Statement drifted", "bad"],
    has_sorry: ["Has sorry", "bad"],
    check_failed: ["Check failed", "bad"],
    unchecked_or_stale: ["Unchecked / stale", "warn"],
    adversarial_failed: ["Adversarial failed", "bad"],
    correspondence_disagrees: ["Correspondence disagrees", "bad"],
    review_pending: ["Review pending", "warn"],
    verified: ["Verified", "good"],
  };

  function lockBadge(lock) {
    if (!lock || lock.state === "unlocked") return ["Lock: unlocked", ""];
    const short = String(lock.statement_sha256 || "").slice(0, 8);
    if (lock.state === "locked_current") return ["Locked · " + short, "good"];
    if (lock.state === "locked_unsure") return ["Lock not certain · " + short, "warn"];
    if (lock.state === "locked_drifted") return ["Lock drifted · " + short, "bad"];
    return ["Lock missing · " + short, "bad"];
  }

  function adversarialBadge(adversarial) {
    if (!adversarial || adversarial.state === "unchecked") return ["Adversarial: unchecked", ""];
    if (adversarial.state === "passed") {
      const count = (adversarial.fresh_passed_kinds || []).length;
      return ["Adversarial: passed (" + count + ")", "good"];
    }
    if (adversarial.state === "failed") return ["Adversarial: failed", "bad"];
    if (adversarial.state === "stale") return ["Adversarial: stale", "warn"];
    return ["Adversarial: inconclusive", "warn"];
  }

  function floorBadge(floor) {
    if (!floor || !floor.state) return null;
    const [label, tone] = FLOOR_LABELS[floor.state] || [String(floor.state), "warn"];
    const declaration = floor.weakest_declaration && floor.state !== "verified"
      ? " · " + floor.weakest_declaration
      : "";
    return ["Floor: " + label + declaration, tone];
  }

  function statusStrip(h, status, button, show, chautauqua) {
    if (!chautauqua) return null;
    const [lockText, lockTone] = lockBadge(chautauqua.statement_lock);
    const [adversarialText, adversarialTone] = adversarialBadge(chautauqua.adversarial);
    const floor = chautauqua.floor;
    const floorInfo = floorBadge(floor);
    const items = [
      status(lockText, lockTone === "bad" ? "bad" : lockTone),
      status(adversarialText, adversarialTone === "bad" ? "bad" : adversarialTone),
    ];
    if (floorInfo) {
      const [floorText, floorTone] = floorInfo;
      items.push(status(floorText, floorTone === "bad" ? "bad" : floorTone));
      if (floor?.weakest_file && floor?.weakest_line && floor.state !== "verified") {
        items.push(button(
          floor.weakest_file + " · L" + floor.weakest_line,
          () => show("source", {path: floor.weakest_file, line: floor.weakest_line}),
          "quiet"
        ));
      }
    }
    return h("div", {class: "row", "aria-label": "Chautauqua Lite state"}, items);
  }

  function chautauquaContent(ui, target, claim, chautauqua, onUpdated) {
    if (!target || !chautauqua) return null;
    const {state, call, h, button, field, input, select, row, status, show, notice} = ui;
    const lock = chautauqua.statement_lock || {};
    const adv = chautauqua.adversarial || {};
    const floor = chautauqua.floor || {};
    const unsure = lock.state === "locked_unsure";
    const urgent = Boolean(lock.drifted || unsure || adv.state === "failed" || floor.state === "statement_drifted");
    if (urgent) (state.parts ||= {}).chautauqua ??= true;

    const lockSection = h("div", {class: "stack", "aria-label": "Statement lock"},
      row(
        h("strong", {}, "Statement lock"),
        status(...lockBadge(lock))
      ),
      lock.drifted && lock.statement_diff
        ? h("pre", {class: "code", "aria-label": "Locked statement diff"}, lock.statement_diff)
        : null,
      unsure && lock.around_diff
        ? h("pre", {class: "code", "aria-label": "Changes around the statement"}, lock.around_diff)
        : null,
      unsure && lock.around_diff == null ? h("span", {class: "small muted"}, "Earlier text not kept") : null,
      lock.locked
        ? h("div", {class: "stack"},
            row(
              field("Reason", input(state.chautauquaUnlockReason || "", "Unlock rationale", v => { state.chautauquaUnlockReason = v; }))
            ),
            unsure ? button("Lock again", async () => {
              const answer = await call("theory/lock_statement", {
                file: target.file,
                name: target.name,
                again: true,
                expected_around_sha256: lock.around_sha256,
                rationale: lock.rationale || "",
                expected_statement: target.statement,
                expected_source_digest: target.source_digest,
                ...(claim ? {block_id: claim.id} : {}),
              });
              notice(answer?.lock_action === "refused" ? "Changed since shown · not locked" : "Statement locked");
              await onUpdated();
            }, "primary") : null,
            button("Unlock statement", async () => {
              await call("theory/unlock_statement", {
                file: target.file,
                name: target.name,
                rationale: state.chautauquaUnlockReason || "",
                expected_statement_sha256: lock.statement_sha256,
                ...(claim ? {block_id: claim.id} : {}),
              });
              state.chautauquaUnlockReason = "";
              notice("Statement unlocked");
              await onUpdated();
            }, lock.drifted ? "primary" : "quiet"))
        : h("div", {class: "stack"},
            row(
              field("Note", input(state.chautauquaLockNote || "", "Scope note", v => { state.chautauquaLockNote = v; }))
            ),
            button("Lock statement", async () => {
              await call("theory/lock_statement", {
                file: target.file,
                name: target.name,
                rationale: state.chautauquaLockNote || "",
                expected_statement: target.statement,
                expected_source_digest: target.source_digest,
                ...(claim ? {block_id: claim.id} : {}),
              });
              state.chautauquaLockNote = "";
              notice("Statement locked");
              await onUpdated();
            }, "primary"))
    );

    const kindRows = KINDS.map(([key, title]) => {
      const entry = (adv.kinds || {})[key] || {status: "unchecked"};
      const tone = entry.status === "passed" ? "good" : entry.status === "failed" ? "bad" : entry.status === "stale" ? "warn" : "";
      return h("div", {class: "item row"},
        h("span", {}, title),
        status(entry.status, tone),
        entry.record?.author ? h("span", {class: "small muted"}, entry.record.author) : null
      );
    });

    const advSection = h("div", {class: "stack", "aria-label": "Adversarial checks"},
      row(h("strong", {}, "Adversarial checks"), status(...adversarialBadge(adv))),
      h("div", {class: "list"}, kindRows),
      row(
        field("Check", select(KINDS, state.chautauquaKind || KINDS[0][0], v => { state.chautauquaKind = v; })),
        field("Outcome", select(OUTCOMES, state.chautauquaOutcome || "passed", v => { state.chautauquaOutcome = v; }))
      ),
      row(
        field("Rationale", input(state.chautauquaRationale || "", "Witness or test result", v => { state.chautauquaRationale = v; }))
      ),
      button("Record adversarial check", async () => {
        await call("theory/record_adversarial", {
          file: target.file,
          name: target.name,
          kind: state.chautauquaKind || KINDS[0][0],
          outcome: state.chautauquaOutcome || "passed",
          rationale: state.chautauquaRationale || "",
          expected_statement: target.statement,
          expected_source_digest: target.source_digest,
          ...(claim ? {block_id: claim.id} : {}),
        });
        state.chautauquaRationale = "";
        notice("Adversarial check recorded");
        await onUpdated();
      })
    );

    const blockers = floor.blockers || [];
    const coneSection = h("div", {class: "stack", "aria-label": "Weakest dependency cone"},
      row(
        h("strong", {}, "Dependency floor"),
        ...(floorBadge(floor) ? [status(...floorBadge(floor))] : []),
        h("span", {class: "small muted"},
          (floor.checked_count ?? 0) + "/" + (floor.cone_count ?? 0) + " checked · " + (floor.locked_count ?? 0) + " locked")
      ),
      blockers.length
        ? h("div", {class: "list"}, blockers.map(item =>
            h("div", {class: "item row"},
              h("span", {class: "mono"}, item.declaration),
              status(item.reason, ["statement_drifted", "has_sorry", "check_failed", "adversarial_failed", "correspondence_disagrees"].includes(item.state) ? "bad" : "warn"),
              item.file && item.line
                ? button(item.file + " · L" + item.line, () => show("source", {path: item.file, line: item.line}), "quiet")
                : null)))
        : status("No cone blockers", "good")
    );

    const summaryLabel = (FLOOR_LABELS[floor.state]?.[0] || "Unchecked") + (lock.locked ? " · locked" : "");
    return {summaryLabel, sections: [lockSection, advSection, coneSection]};
  }

  return {statusStrip, chautauquaContent};
})();
