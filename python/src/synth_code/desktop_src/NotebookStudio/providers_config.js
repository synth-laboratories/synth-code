// Declarative API-key and subscription provider configuration panel.
const NotebookProvidersConfig = (() => {
  "use strict";

  const tone = readiness => {
    if (readiness === "ready") return "good";
    if (readiness === "invalid" || readiness === "offline") return "bad";
    return "warn";
  };

  const kept = reply => reply?.remains?.length ? ` · Key kept in ${reply.remains.join(", ")}` : "";

  function buildContent(ui, listResult, presetResult) {
    const { state, call, h, button, field, input, select, row, status, detail, refresh, notice } = ui;
    const providers = Array.isArray(listResult?.providers) ? listResult.providers : [];
    const presets = Array.isArray(presetResult?.presets) ? presetResult.presets : [];
    const readyCount = providers.filter(p => p.available).length;
    const summaryLabel = providers.length
      ? `${readyCount}/${providers.length} ready`
      : "None configured";

    // A key is for one address. Another address needs the person's word that the key goes.
    const configure = async (params, label, words) => {
      try {
        await call("providers/configure", params);
        state.keyInTheWay = null;
        state.customProviderOpen = false;
        notice(words);
      } catch (error) {
        if (!["provider_key_for_another_address", "provider_key_address_unknown"].includes(error.code)) throw error;
        state.keyInTheWay = { params, label, words };
      }
      refresh();
    };
    const asked = state.keyInTheWay;
    const question = asked ? row(
      h("span", { class: "grow" }, `Delete the key of ${asked.label} in ${listResult?.key_folder}?`),
      button("Delete key", () => configure({ ...asked.params, delete_stored_key: true }, asked.label, asked.words), "danger"),
      button("Keep", () => { state.keyInTheWay = null; refresh(); }, "quiet")
    ) : null;

    const quickRow = row(
      ...presets
        .filter(p => ["morph", "reflection", "openrouter", "anthropic", "openai"].includes(p.preset))
        .map(p => button(p.label, () => configure({ preset: p.preset }, p.label, `${p.label} configured`), "quiet"))
    );

    const listNodes = providers.map(p => {
      const keyInput = input("", "Password / API key");
      keyInput.type = "password";
      keyInput.autocomplete = "off";
      const testOut = state.providerTests?.[p.provider];
      return h("div", { class: "item stack", "data-provider": p.provider },
        row(
          status(p.status_label || p.readiness, tone(p.readiness)),
          h("span", { class: "grow" }, p.label || p.provider),
          h("span", { class: "pill" }, p.wire_pattern || ""),
          h("span", { class: "pill" }, p.auth_pattern || ""),
          p.agent_use === "on" ? h("span", { class: "pill" }, "Agents") : null
        ),
        p.base_url ? h("div", { class: "small muted" }, p.base_url) : null,
        p.models?.length ? h("div", { class: "small" }, p.models.join(" · ")) : null,
        p.key_found_in ? h("div", { class: "small" }, `Key found in ${p.key_found_in}`) : null,
        p.agent_use === "permission_unreadable" ? status("Permission unreadable", "bad") : null,
        p.matched_source ? h("div", { class: "small muted" }, `Source · ${p.matched_source}`) : null,
        testOut ? status(
          testOut.ok
            ? `OK · ${testOut.discovered_models?.length || 0} models (${testOut.latency_ms || 0} ms)`
            : (testOut.error || "Test failed"),
          testOut.ok ? "good" : "bad"
        ) : null,
        row(
          p.error === "provider_key_not_confirmed" ? button("Use key", async () => {
            await call("providers/confirm_key", { id: p.provider, base_url: p.base_url });
            refresh();
          }, "primary") : null,
          p.error === "provider_record_unreadable" ? null : button("Test", async () => {
            state.providerTests ||= {};
            state.providerTests[p.provider] = await call("providers/test", { id: p.provider });
            refresh();
          }, "quiet"),
          p.error === "provider_record_unreadable" ? null : button(state.editKeyFor === p.provider ? "Hide key" : "Set key", () => {
            state.editKeyFor = state.editKeyFor === p.provider ? "" : p.provider;
            refresh();
          }, "quiet"),
          ["on", "off", "elsewhere", "permission_unreadable"].includes(p.agent_use) ? button(
            p.agent_use === "on" ? "Turn off for agents" : "Use for agents", async () => {
              const reply = await call("providers/agent_use", { id: p.provider, on: p.agent_use !== "on" });
              if (reply?.ended?.length) notice(`${p.label || p.provider} off for agents · ${reply.ended.join(", ")}`);
              refresh();
            }, "quiet") : null,
          p.key_places?.length ? button("Delete key", () => { state.deleteKeyOf = p.provider; refresh(); }, "danger") : null,
          button("Remove", async () => {
            const reply = await call("providers/remove", { id: p.provider });
            notice(`${p.label || p.provider} removed${kept(reply)}`);
            refresh();
          }, "danger")
        ),
        state.deleteKeyOf === p.provider && p.key_places?.length ? row(
          h("span", { class: "grow" }, `Delete the key in ${p.key_places.join(", ")}?`),
          button("Delete", async () => {
            const reply = await call("providers/delete_secret", { id: p.provider, places: p.key_places });
            state.deleteKeyOf = "";
            notice(`Key of ${p.label || p.provider} deleted${kept(reply)}`);
            refresh();
          }, "danger"),
          button("Keep", () => { state.deleteKeyOf = ""; refresh(); }, "quiet")
        ) : null,
        state.editKeyFor === p.provider ? row(
          keyInput,
          button("Save key", async () => {
            const secret = keyInput.value.trim();
            if (!secret) return;
            await call("providers/set_secret", { id: p.provider, secret });
            keyInput.value = "";
            state.editKeyFor = "";
            notice(`Key saved for ${p.label || p.provider}`);
            refresh();
          }, "primary")
        ) : null,
        detail("Pattern", {
          ID: p.provider,
          Wire: p.wire_pattern,
          Auth: p.auth_pattern,
          Default: p.default_model || "—",
        })
      );
    });

    const addOpen = !!state.customProviderOpen;
    const idIn = input(state.cpId || "", "provider-id");
    const labelIn = input(state.cpLabel || "", "Display label");
    const urlIn = input(state.cpUrl || "", "https://api.example.com/v1");
    const modelIn = input(state.cpModel || "", "model-id");
    const envIn = input(state.cpEnv || "", "PROVIDER_API_KEY");
    const wireSel = select(
      [["openai_chat", "OpenAI Chat"], ["openai_responses", "OpenAI Responses"], ["anthropic_messages", "Anthropic Messages"]],
      state.cpWire || "openai_chat"
    );
    const authSel = select(
      [["bearer_api_key", "Bearer API key"], ["header_api_key", "Header API key"], ["oauth_token_file", "OAuth token file"]],
      state.cpAuth || "bearer_api_key"
    );

    const customForm = addOpen ? h("div", { class: "item stack" },
      field("ID", idIn),
      field("Label", labelIn),
      field("Wire", wireSel),
      field("Auth", authSel),
      field("Base URL", urlIn),
      field("Default model", modelIn),
      field("Env var", envIn),
      row(
        button("Save provider", async () => {
          const sources = envIn.value.trim()
            ? [{ kind: "env", env_var: envIn.value.trim() }, { kind: "owner_secret" }]
            : [{ kind: "owner_secret" }];
          Object.assign(state, { cpId: idIn.value, cpLabel: labelIn.value, cpUrl: urlIn.value, cpModel: modelIn.value,
            cpEnv: envIn.value, cpWire: wireSel.value, cpAuth: authSel.value });
          const label = labelIn.value.trim() || idIn.value.trim();
          await configure({
            id: idIn.value.trim(),
            label,
            wire_pattern: wireSel.value,
            auth_pattern: authSel.value,
            base_url: urlIn.value.trim(),
            default_model: modelIn.value.trim() || null,
            models: modelIn.value.trim() ? [modelIn.value.trim()] : [],
            credential_sources: sources,
          }, label, "Provider saved");
        }, "primary"),
        button("Cancel", () => { state.customProviderOpen = false; refresh(); }, "quiet")
      )
    ) : null;

    const sections = [
      h("div", { class: "stack" },
        quickRow,
        question,
        row(button(addOpen ? "Close custom" : "Custom provider", () => {
          state.customProviderOpen = !state.customProviderOpen;
          refresh();
        }, "quiet")),
        customForm,
        listNodes.length ? h("div", { class: "list" }, listNodes) : status("No custom providers")
      )
    ];
    return { summaryLabel, sections };
  }

  return { buildContent };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookProvidersConfig = NotebookProvidersConfig;
