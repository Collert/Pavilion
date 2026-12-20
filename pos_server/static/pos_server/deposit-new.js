// Make a deposit (pos_server/deposits.py: cash_deposit_new): adds up what goes into the envelope while the counts
// are ticked and the amounts typed, and compares it with the envelope's own count. The server works it out again.
import { fmt, fmtSigned, toCents } from "./staff-ui.js";
import { wireCount } from "./cash-count.js";

const form = document.getElementById("deposit-form");
if (form) {
    const rows = [...form.querySelectorAll(".dep-row")];
    const expected = () => rows.reduce((sum, row) => {
        if (!row.querySelector("[name=counts]").checked) return sum;
        const left = row.querySelector(".dep-left input");
        return sum + Number(row.dataset.counted) - (left ? toCents(left.value) || 0 : 0);
    }, 0);
    let counted = 0;
    function show() {
        const total = expected();
        rows.forEach((row) => row.classList.toggle("on", row.querySelector("[name=counts]").checked));
        document.getElementById("dep-amount").textContent = fmt(counted || Math.max(0, total));
        const check = document.getElementById("dep-check");
        check.hidden = !counted;
        check.className = "dep-check" + (counted === total ? "" : " off");
        document.getElementById("dep-check-text").textContent = counted === total ? gettext("It matches the counts.")
            : interpolate(gettext("The counts say %s."), [fmt(total)]);
        document.getElementById("dep-check-amount").textContent = counted === total ? "" : fmtSigned(counted - total);
        document.getElementById("dep-go").disabled = total <= 0;
    }
    wireCount(form.querySelector("[data-cash-count]"), (total) => { counted = total; show(); });
    form.addEventListener("input", show);
    show();
}
