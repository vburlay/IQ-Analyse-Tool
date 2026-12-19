window.dashAgGridComponentFunctions = window.dashAgGridComponentFunctions || {};

window.dashAgGridComponentFunctions.PivotCalculation = function (props) {
    const { eGridCell, value, valueFormatted } = props;
    const [open, setOpen] = React.useState(false);
    const popup = React.useRef(null);

    React.useEffect(() => {
        const toggle = () => setOpen(previous => !previous);
        const key = event => {
            if (event.key === "Enter") toggle();
        };
        eGridCell.addEventListener("click", toggle);
        eGridCell.addEventListener("keydown", key);
        return () => {
            eGridCell.removeEventListener("click", toggle);
            eGridCell.removeEventListener("keydown", key);
        };
    }, [eGridCell]);

    React.useLayoutEffect(() => {
        if (!open) return;
        const box = popup.current;
        const rect = eGridCell.getBoundingClientRect();
        const margin = 8;
        const below = rect.bottom + margin;
        const top = below + box.offsetHeight <= window.innerHeight - margin
            ? below : rect.top - box.offsetHeight - margin;
        box.style.top = Math.max(margin, top) + "px";
        box.style.left = Math.max(margin, Math.min(rect.right - box.offsetWidth,
            window.innerWidth - box.offsetWidth - margin)) + "px";

        const close = () => setOpen(false);
        const outside = event => {
            if (!eGridCell.contains(event.target) && !box.contains(event.target)) close();
        };
        const escape = event => { if (event.key === "Escape") close(); };
        document.addEventListener("pointerdown", outside, true);
        document.addEventListener("keydown", escape);
        window.addEventListener("scroll", close, true);
        window.addEventListener("wheel", close, {capture: true, passive: true});
        window.addEventListener("resize", close);
        return () => {
            document.removeEventListener("pointerdown", outside, true);
            document.removeEventListener("keydown", escape);
            window.removeEventListener("scroll", close, true);
            window.removeEventListener("wheel", close, true);
            window.removeEventListener("resize", close);
        };
    }, [open, eGridCell]);

    return React.createElement(React.Fragment, null, valueFormatted ?? value,
        open && ReactDOM.createPortal(pivotDetails(props, popup), document.body));
};

function pivotDetails(props, popup) {
    const { data, colDef, categories, earnings, rate } = props;
    if (!data) return null;
    const h = React.createElement;
    const num = value => value.toLocaleString("de-DE", {maximumFractionDigits: 2});
    const field = colDef.field;
    const potential = num(data.Potential);
    const income = num(data.Ertrag);
    const share = num(data.Ertragsanteil);
    const expected = num(data.Potential_x_Ertragsanteil);
    const scope = data.SV === "Gesamtergebnis" ? data.SV : "SV " + data.SV;
    let title = colDef.headerName;
    let unit = "Lückentage";
    let parts, formula, calculation;
    switch (field) {
        case "Potential":
            parts = categories;
            formula = "Summe aller Ergebnisschlüssel";
            break;
        case "Ertrag":
            parts = earnings;
            formula = "Summe dieser drei Ergebnisschlüssel";
            break;
        case "Ertragsanteil":
            unit = "%";
            formula = "Ertrag ÷ Potential × 100";
            calculation = data.Potential
                ? income + " ÷ " + potential + " × 100 ≈ " + num(data.Ertrag / data.Potential * 100) + " %"
                : "Bei 0 Lückentagen beträgt der Anteil 0 %.";
            break;
        case "11 Euro pro Tag":
            title = "Ertragswert";
            unit = "€";
            formula = "Ertrag × " + num(rate) + " € pro Tag";
            calculation = income + " × " + num(rate) + " €";
            break;
        case "Potential_x_Ertragsanteil":
            title = "Erwartete Lückentage";
            formula = "Potential × gerundeter Ertragsanteil";
            calculation = potential + " × " + share + " %";
            break;
        case "Potential_x_Ertragsanteil-Euro":
            unit = "€";
            formula = "Erwartete Lückentage × " + num(rate) + " € pro Tag";
            calculation = expected + " × " + num(rate) + " €";
            break;
        default:
            return null;
    }
    return h("div", {className: "pivot-calculation", ref: popup, role: "tooltip"},
        h("div", {className: "pivot-calculation-heading"}, h("strong", null, title), h("span", null, scope)),
        h("div", {className: "pivot-calculation-formula"}, formula),
        parts ? parts.map(name => h("div", {key: name, className: "pivot-calculation-line"},
            h("span", null, name), h("b", null, num(data[name]))))
            : h("div", null, calculation),
        h("div", {className: "pivot-calculation-total"},
            h("span", null, field === "Ertragsanteil" && data.Potential ? "Gerundet" : "Ergebnis"),
            h("strong", null, num(data[field]) + " " + unit))
    );
};
