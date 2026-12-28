/**
 * Duesly - the page holds the example book and posts it.
 *
 * The book is loaded once and kept in this tab. Pressing Run sends it to the
 * API, and the API answers with the run computed from exactly that input. No
 * session, no cookie, no database behind it: the same book always produces the
 * same answer, which is the whole point of a demo you can inspect twice.
 */

const state = { book: null, running: false };

const money = (minor) => `Rs ${(minor / 100).toLocaleString("en-IN", { minimumFractionDigits: 2 })}`;
const $ = (id) => document.getElementById(id);

async function loadBook() {
  const response = await fetch("./api/book", { headers: { accept: "application/json" } });
  if (!response.ok) throw new Error(`book request failed: ${response.status}`);
  state.book = await response.json();
  $("banner").innerHTML =
    `<b>${state.book.label}</b> &middot; as of ${state.book.as_of.replace("T", " ")} &middot; ` +
    `${state.book.invoices.length} invoices, ${state.book.credits.length} bank credits. ` +
    `The page posts this book to the API on every run; the API keeps nothing.`;
  renderBook();
}

function renderBook() {
  const tbody = document.querySelector("#invoices tbody");
  tbody.innerHTML = state.book.invoices.map((invoice) => `
    <tr>
      <td>${esc(invoice.invoice_id)}</td>
      <td>${esc(invoice.customer)}</td>
      <td class="num">${money(invoice.amount_minor)}</td>
      <td>${esc(invoice.issued_on)}</td>
      <td class="num">&ndash;</td>
      <td><span class="pill open">${esc(invoice.dispute_note ? "disputed" : "open")}</span></td>
      <td>${esc(invoice.stage || "none")}</td>
      <td class="num">${invoice.reminders_sent || 0}</td>
    </tr>`).join("");
}

async function run() {
  if (state.running || !state.book) return;
  state.running = true;
  $("run").disabled = true;
  $("audit").textContent = "Running the book through the pipeline…";
  try {
    const response = await fetch("./api/run", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(state.book),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `run failed: ${response.status}`);
    renderResult(result);
  } catch (error) {
    $("audit").textContent = `Could not run: ${error.message}`;
  } finally {
    state.running = false;
    $("run").disabled = false;
  }
}

function renderResult(result) {
  const byId = new Map(result.invoices.map((i) => [i.invoice_id, i]));
  const tbody = document.querySelector("#invoices tbody");
  tbody.innerHTML = state.book.invoices.map((invoice) => {
    const out = byId.get(invoice.invoice_id) || {};
    const events = (out.events || []).map((event) => {
      const cls = event.action === "reminder.sent" ? "sent"
        : event.action === "payment.matched" ? "matched" : "blocked";
      return `<div class="${cls}">${esc(event.action)} &middot; ${esc(event.reason)}</div>`;
    }).join("");
    return `
      <tr>
        <td>${esc(invoice.invoice_id)}</td>
        <td>${esc(invoice.customer)}<div class="events">${events}</div></td>
        <td class="num">${money(out.outstanding_minor ?? invoice.amount_minor)}</td>
        <td>${esc(out.due_on || invoice.issued_on)}</td>
        <td class="num">${out.days_late ?? "–"}</td>
        <td><span class="pill ${esc(out.state || "open")}">${esc(out.state || "open")}</span></td>
        <td>${esc(out.stage || "none")}</td>
        <td class="num">${out.reminders_sent ?? 0}</td>
      </tr>`;
  }).join("");

  const m = result.metrics;
  $("metrics").innerHTML = [
    [m.reminders_sent, "reminders sent"],
    [m.settled, "invoices settled"],
    [m.partial, "part paid"],
    [m.blocked, "reminders refused"],
    [m.escalated, "escalated to a human"],
    [m.dead_tasks, "dead tasks"],
  ].map(([value, label]) => `<div class="metric"><b>${value}</b><span>${label}</span></div>`).join("");

  const lines = result.audit.map((row) =>
    `${row.ts.slice(11, 19)}  ${row.actor.padEnd(10)} ${row.action.padEnd(24)} ${row.reason}`);
  $("audit").textContent =
    `${result.run.processed} tasks, ${result.run.succeeded} succeeded, ` +
    `${result.run.retried} retried, ${result.run.dead} dead ` +
    `(model calls ${result.run.model_calls}, template fallbacks ${result.run.template_fallbacks})\n\n` +
    lines.join("\n");
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

$("run").addEventListener("click", run);
loadBook().catch((error) => {
  $("banner").textContent = `Could not load the example book: ${error.message}`;
});
