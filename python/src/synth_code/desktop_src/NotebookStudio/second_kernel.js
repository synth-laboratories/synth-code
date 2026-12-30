// What a second, independent kernel said about a proof that Lean accepted.
const NotebookSecondKernel = (() => {
  "use strict";

  const STOPS = {
    second_kernel_time_limit: "time limit", second_kernel_memory_limit: "memory limit",
    second_kernel_export_limit: "size limit",
  };

  // Null for a check that has no such record: one from before 0.0.8, or one that ended without a proof.
  function badge(status, receipt) {
    const second = receipt.second_kernel;
    if (!second) return null;
    const name = second.kernel || "Second kernel";
    if (second.result === "refused") return status(name + " refused", "bad");
    // Anything else speaks about a proof, so it is shown only beside one.
    if (receipt.status !== "checked") return null;
    if (second.result === "agreed") return status("Checked by Lean and " + name, "good");
    if (second.result === "stopped") return status([name + " stopped", STOPS[second.reason]].filter(Boolean).join(" · "), "warn");
    return status("Checked by Lean only");
  }

  return { badge };
})();
