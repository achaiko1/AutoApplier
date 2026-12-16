// Extract application-form questions from the current page.
// Returns [{key, label, type, required, options, description, maxLength}] and tags every
// control with data-ja="<key>" (options with data-ja-opt="<key>:<index>") so Python can act on them.
(() => {
  const clean = (s) => (s || "").replace(/\s+/g, " ").replace(/\*\s*$/, "").trim();
  const visible = (el) => {
    if (!el) return false;
    const st = getComputedStyle(el);
    if (st.display === "none" || st.visibility === "hidden") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 || r.height > 0 || el.type === "file";
  };
  const textOf = (el) => clean(el ? el.innerText || el.textContent : "");
  const byIdText = (ids) => (ids || "").split(/\s+/).map((i) => document.getElementById(i)).filter(Boolean).map(textOf).join(" ");
  const root = document.querySelector("#application-form, form#application_form, .application-form, form[action*='apply'], form") || document.body;
  const out = [];
  let n = 0;
  const seenGroups = new Set();

  const containerOf = (el) => {
    let c = el.parentElement;
    for (let i = 0; i < 7 && c && c !== root; i++, c = c.parentElement) {
      if (c.matches("[data-field-path], .field-wrapper, li.application-question, .application-question, fieldset, .question, [class*='question']")) return c;
    }
    return el.parentElement;
  };
  const labelFor = (el, cont) => {
    let t = "";
    if (el.getAttribute("aria-labelledby")) t = byIdText(el.getAttribute("aria-labelledby"));
    if (!t && el.id) {
      const l = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) t = textOf(l);
    }
    if (!t && cont) {
      const lg = cont.querySelector(":scope > legend, legend, :scope > label, .application-label, .text, [class*='label'], label, p");
      if (lg && !lg.contains(el)) t = textOf(lg);
    }
    if (!t) t = el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.name || "";
    return clean(t).slice(0, 500);
  };
  const titleOf = (cont) => cont && cont.querySelector(":scope > legend, :scope > label, .ashby-application-form-question-title, :scope > fieldset > legend, :scope > fieldset > label");
  // Ashby marks a required question only with a class on its title (no asterisk in the text, 2026-12-16)
  const titleRequired = (cont) => { const t = titleOf(cont) || (cont && cont.querySelector("label,legend")); return !!(t && /(^|[\s_-])required/i.test(t.className || "")); };
  const isRequired = (el, label, cont) =>
    !!(el.required || el.getAttribute("aria-required") === "true" || titleRequired(cont) || /\*\s*$/.test((cont && cont.querySelector("label,legend") ? (cont.querySelector("label,legend").innerText || "") : "").trim()) ||
       /\*$/.test(label) || (cont && /\(required\)|✱/i.test(cont.innerText || "")));

  const add = (f) => { out.push(f); };

  // 1) Yes/No button groups (Ashby style)
  root.querySelectorAll("[data-field-path], .field-wrapper, fieldset").forEach((cont) => {
    const btns = Array.from(cont.querySelectorAll("button[data-option], button[aria-pressed]")).filter(visible);
    if (btns.length >= 2 && btns.length <= 6 && !cont.querySelector("input[type=text],textarea,select")) {
      const key = "ja" + n++;
      cont.setAttribute("data-ja", key);
      btns.forEach((b, i) => b.setAttribute("data-ja-opt", key + ":" + i));
      const hidden = cont.querySelector("input[type=checkbox]");
      if (hidden) seenGroups.add(hidden);
      const lab = labelFor(btns[0], cont);
      add({ key, label: lab, type: "button_group", required: isRequired(hidden || btns[0], lab, cont),
            options: btns.map(textOf), description: "" });
    }
  });

  // 2) native controls
  const controls = Array.from(root.querySelectorAll("input, select, textarea"));
  for (const el of controls) {
    if (seenGroups.has(el)) continue;
    const type = (el.getAttribute("type") || el.tagName).toLowerCase();
    if (["hidden", "submit", "button", "reset", "image", "search"].includes(type)) continue;
    if (el.closest("[aria-hidden=true]") && type !== "file") continue;
    if (el.tabIndex === -1 && type === "text" && !el.getAttribute("role")) continue; // react-select shadow inputs
    if (type !== "file" && !visible(el)) continue;
    const cont = containerOf(el);
    // a checkbox list whose boxes each carry their own name (Ashby multi-select: name="No", name="Yes"...)
    const boxSet = type === "checkbox" ? (el.closest("fieldset") || el.closest(".ashby-application-form-input-checkbox-group")) : null;
    const boxes = boxSet ? Array.from(boxSet.querySelectorAll("input[type=checkbox]")) : [];
    if (type === "radio" || boxes.length > 1 || (type === "checkbox" && el.name && root.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`).length > 1)) {
      if (boxes.length > 1 && seenGroups.has(boxSet)) continue;
      const gname = el.name || ("anon" + n);
      if (boxes.length <= 1 && seenGroups.has("g:" + gname)) continue;
      if (boxes.length > 1) seenGroups.add(boxSet); else seenGroups.add("g:" + gname);
      const members = boxes.length > 1 ? boxes : el.name ? Array.from(root.querySelectorAll(`input[name="${CSS.escape(el.name)}"]`)) : [el];
      const key = "ja" + n++;
      const gcont = boxes.length > 1 ? (boxSet.closest("[data-field-path]") || boxSet) :
        members.length > 1 ? (members[0].closest("fieldset") || containerOf(members[0].parentElement)) : cont;
      if (gcont) gcont.setAttribute("data-ja", key);
      const opts = members.map((m, i) => {
        m.setAttribute("data-ja-opt", key + ":" + i);
        const l = (m.id && root.querySelector(`label[for="${CSS.escape(m.id)}"]`)) || m.closest("label");
        return clean(l ? textOf(l) : m.value);
      });
      // the question is the group's title, never the first option's own label
      const gt = members.length > 1 ? titleOf(gcont) || titleOf(members[0].closest("fieldset")) : null;
      const lab = gt && !gt.contains(members[0]) ? clean(textOf(gt)).slice(0, 500) : labelFor(members[0], gcont);
      add({ key, label: lab, type: type === "radio" ? "radio" : "checkbox_group",
            required: members.some((m) => m.required) || isRequired(members[0], lab, gcont), options: opts, description: "" });
      continue;
    }
    const key = "ja" + n++;
    el.setAttribute("data-ja", key);
    let ftype = type;
    if (el.tagName === "SELECT") ftype = "select";
    else if (el.tagName === "TEXTAREA") ftype = "textarea";
    else if (el.getAttribute("role") === "combobox") ftype = "combobox";
    else if (!["file", "checkbox", "email", "tel", "url", "number", "date"].includes(ftype)) ftype = "text";
    let lab = labelFor(el, cont);
    let fileReq = false;
    if (ftype === "file") {
      // Upload widgets label their button ("Attach"); the question is in a nearby heading.
      let c = el.parentElement;
      for (let i = 0; i < 6 && c && c !== root; i++, c = c.parentElement) {
        const h = Array.from(c.querySelectorAll("[id^='upload-label'], .label, [class*='label'], label, h3, h4, legend"))
          .map((x) => textOf(x)).find((t) => t && !/^(attach|upload( file)?|browse|choose file|dropbox|google drive|enter manually)$/i.test(t));
        if (h) { lab = h.slice(0, 200); fileReq = /\*/.test(h) || (c.innerText || "").includes("*"); break; }
      }
      if (el.id) { const ul = document.getElementById("upload-label-" + el.id); if (ul) { lab = textOf(ul); fileReq = /\*/.test(ul.innerText); } }
    }
    const opts = el.tagName === "SELECT" ? Array.from(el.options).map((o) => clean(o.text)) : [];
    const desc = cont ? clean(Array.from(cont.querySelectorAll("[id$='-description'], .help-text, .description")).map(textOf).join(" ")).slice(0, 400) : "";
    add({ key, label: ftype === "checkbox" && !lab ? textOf(el.closest("label")) : lab, type: ftype,
          required: isRequired(el, lab, cont) || fileReq, options: opts, description: desc,
          maxLength: el.maxLength > 0 && el.maxLength < 100000 ? el.maxLength : null,
          accept: el.getAttribute("accept") || "" });
  }
  return out;
})()
