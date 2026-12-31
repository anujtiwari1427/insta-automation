const $ = (s) => document.querySelector(s);
$("#example")?.addEventListener("submit", (e) => {
  e.preventDefault();
  $("#sample").textContent = /\bguide\b/i.test($("#example input").value)
    ? "Matched “guide” — Hi @sam, here’s the guide you asked for!"
    : "No match. Try including “guide” in the comment.";
});
document
  .querySelectorAll("time")
  .forEach(
    (t) =>
      (t.textContent = new Date(
        t.textContent.replace(" ", "T") + "Z",
      ).toLocaleString()),
  );
document
  .querySelectorAll("form[data-confirm]")
  .forEach((f) => (f.onsubmit = (e) => confirm(f.dataset.confirm)));
$("#schedule")?.addEventListener("submit", (e) => {
  e.target.elements.run_at.value = new Date($("#date").value).toISOString();
});
$("#tester")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target,
    out = $("output");
  out.textContent = "Checking…";
  try {
    const r = await fetch(f.action, { method: "POST", body: new FormData(f) });
    const data = await r.json();
    out.textContent = data.keyword
      ? [
          "Matched " + data.keyword,
          data.reply && "Reply · " + data.reply,
          data.dm && "DM · " + data.dm,
        ]
          .filter(Boolean)
          .join("\n")
      : "No matching active rule.";
  } catch {
    out.textContent = "Preview unavailable. Reload and try again.";
  }
});
$("input[type=search]")?.addEventListener("input", (e) => {
  const rows = [...document.querySelectorAll(".comment")];
  rows.forEach(
    (row) =>
      (row.hidden = !row.textContent
        .toLowerCase()
        .includes(e.target.value.toLowerCase())),
  );
  $("#empty").hidden = !rows.length || rows.some((r) => !r.hidden);
});
document.addEventListener("submit", (e) => {
  if (!e.defaultPrevented) e.target.querySelector("button").disabled = true;
});
window.addEventListener("pageshow", () =>
  document.querySelectorAll("button").forEach((b) => (b.disabled = false)),
);
