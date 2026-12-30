"use strict";

// This Mac sensitive local store & outbound byte-diff preview gate UI.
const NotebookLocalStore = (() => {
  const short = (value, limit = 96) => {
    const text = String(value || "").trim().replace(/\s+/g, " ");
    return text.length > limit ? text.slice(0, limit) + "…" : text;
  };

  const validCount = value => Number.isSafeInteger(value) && value >= 0;
  const fileLabel = count => validCount(count)
    ? count + (count === 1 ? " file" : " files") : "File count unavailable";

  function statusTone(state) {
    if (state === "approved") return "good";
    if (state === "denied") return "bad";
    if (state === "pending") return "warn";
    return "";
  }

  function renderCollection(ui, storeStatus) {
    const { state, call, h, button, field, input, row, status, notice, refresh } = ui;
    state.localStorePath ??= "";
    const listed = Array.isArray(storeStatus?.indexed_files);
    const files = listed ? storeStatus.indexed_files : [];
    const items = files.map(item =>
      h("div", { class: "item stack", "data-indexed-path": item.path },
        row(
          h("span", { class: "grow mono small" }, item.path),
          status(item.source_kind || "other"),
          item.revision ? h("span", { class: "small muted" }, item.revision) : null,
          item.adverse_results?.length
            ? status(item.adverse_results.length + " adverse", "warn")
            : null,
          button("Remove", async () => {
            await call("local_store/remove", { path: item.path });
            if (state.localStoreSearch) {
              state.localStoreSearch = await call("local_store/search", {
                query: state.localStoreQuery || "",
                limit: 20,
              });
            }
            notice("Removed");
            refresh();
          }, "quiet")
        ),
        item.claim_excerpt ? h("div", { class: "small muted" }, short(item.claim_excerpt)) : null
      )
    );
    return h("div", { class: "stack", "aria-label": "This Mac collection" },
      row(
        h("strong", {}, "Collection"),
        status("Offline", "good"),
        status(fileLabel(listed ? files.length : null))
      ),
      field("Path", input(state.localStorePath, "Path or glob", value => {
        state.localStorePath = value;
      })),
      row(
        button("Include", async () => {
          await call("local_store/include", { path: state.localStorePath || "" });
          state.localStorePath = "";
          notice("Indexed");
          refresh();
        }, "primary"),
        button("Rebuild", async () => {
          const rebuilt = await call("local_store/rebuild", {});
          const count = rebuilt?.indexed_count;
          notice(validCount(count) ? "Rebuilt · " + count : "Rebuild count unavailable");
          refresh();
        }, "quiet")
      ),
      items.length ? h("div", { class: "list" }, items)
        : listed ? status("No indexed files") : status("Collection unavailable", "warn")
    );
  }

  function renderSearch(ui) {
    const { state, call, h, button, field, input, row, status, detail, refresh } = ui;
    state.localStoreQuery ??= "";
    const result = state.localStoreSearch || null;
    const hits = result?.hits || [];
    const hitItems = hits.map(hit =>
      h("div", { class: "item stack", "data-search-hit": hit.path },
        row(
          h("span", { class: "grow mono small" }, hit.path),
          status(hit.source_kind || "other"),
          hit.date ? h("span", { class: "small muted" }, String(hit.date).slice(0, 10)) : null,
          hit.revision ? h("span", { class: "small muted" }, hit.revision) : null
        ),
        hit.claim_excerpt ? h("div", { class: "small" }, short(hit.claim_excerpt, 120)) : null,
        h("pre", { class: "code" }, hit.quote || ""),
        row(
          h("span", { class: "pill" }, "bytes " + hit.byte_start + "–" + hit.byte_end),
          ...(hit.conditions || []).slice(0, 2).map(cond =>
            h("span", { class: "pill" }, short(cond, 40))
          ),
          ...(hit.adverse_results || []).slice(0, 2).map(adv =>
            status(short(adv, 40), "warn")
          )
        ),
        detail("Details", {
          "File SHA-256": hit.file_sha256,
          "Quote SHA-256": hit.quote_sha256,
          "Date": hit.date,
        })
      )
    );
    return h("div", { class: "stack", "aria-label": "Local Fast search" },
      row(h("strong", {}, "Local Fast"), result ? status(hits.length + " hits") : null),
      field("Query", input(state.localStoreQuery, "Search collection", value => {
        state.localStoreQuery = value;
      })),
      row(
        button("Search", async () => {
          state.localStoreSearch = await call("local_store/search", {
            query: state.localStoreQuery || "",
            limit: 20,
          });
          refresh();
        })
      ),
      result
        ? (hitItems.length ? h("div", { class: "list" }, hitItems) : status("No matches"))
        : null
    );
  }

  function renderOutbound(ui, outbound) {
    const { call, h, button, row, status, detail, notice, refresh } = ui;
    const listed = Array.isArray(outbound?.previews);
    const previews = listed ? outbound.previews : [];
    const pendingCount = outbound?.pending_count;
    const rows = previews.map(rec => {
      const pending = rec.status === "pending";
      const digestShort = String(rec.payload_sha256 || "").slice(0, 12);
      const findings = rec.findings || [];
      return h("div", { class: "item stack", "data-preview-id": rec.preview_id },
        row(
          status(rec.status || "pending", statusTone(rec.status)),
          h("span", { class: "grow small mono" }, (rec.provider || "") + " · " + (rec.model || "")),
          digestShort ? h("span", { class: "small muted mono" }, digestShort) : null
        ),
        row(
          h("span", { class: "pill" }, validCount(rec.payload_bytes_len)
            ? rec.payload_bytes_len + " B" : "Payload size unavailable"),
          rec.redactions_required ? status("Redacted · " + findings.length, "warn") : status("Clean", "good"),
          rec.unredacted_secrets_remaining ? status("Secrets remaining", "bad") : null,
          rec.consumed ? status("Sent", "good") : null
        ),
        rec.purpose ? h("div", { class: "small muted" }, short(rec.purpose, 100)) : null,
        rec.byte_diff ? h("pre", { class: "code", "aria-label": "Outbound byte diff" }, rec.byte_diff) : null,
        detail("Details", {
          "Payload SHA-256": rec.payload_sha256,
          "Raw SHA-256": rec.raw_sha256,
          "Approval ID": rec.approval_id,
          "Reviewer": rec.reviewer,
        }),
        pending ? row(
          button("Deny", async () => {
            await call("local_store/deny_outbound", {
              preview_id: rec.preview_id,
              reason: "denied",
            });
            notice("Outbound denied");
            refresh();
          }, "danger")
        ) : null
      );
    });
    return h("div", { class: "stack", "aria-label": "Outbound preview gate" },
      row(
        h("strong", {}, "Outbound Gate"),
        validCount(pendingCount) ? status(pendingCount + " pending", pendingCount ? "warn" : "good")
          : status("Pending count unavailable", "warn")
      ),
      rows.length ? h("div", { class: "list" }, rows)
        : listed ? status("No outbound previews") : status("Outbound previews unavailable", "warn")
    );
  }

  function buildContent(ui, storeStatus, outbound) {
    const pendingCount = outbound?.pending_count;
    const pending = !validCount(pendingCount) ? "Pending count unavailable"
      : pendingCount ? pendingCount + " pending" : "";
    const summaryLabel = fileLabel(storeStatus?.indexed_count) + (pending ? " · " + pending : "");
    return {
      summaryLabel,
      sections: [
        renderCollection(ui, storeStatus),
        renderSearch(ui),
        renderOutbound(ui, outbound),
      ],
    };
  }

  return { buildContent };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookLocalStore = NotebookLocalStore;
