module.exports = {
  content: ["./templates/**/*.html", "./static/**/*.js"],
  safelist: [
    "hidden", "opacity-70", "pointer-events-none", "opacity-40",
    "bg-indigo-600", "hover:bg-indigo-700", "border-indigo-600",
    "btn-primary", "btn-ghost", "text-white",
    "bg-emerald-50", "text-emerald-700", "bg-amber-50", "text-amber-700",
    "bg-red-50", "text-red-700", "bg-rose-50", "text-rose-700",
    "sidebar-collapsed", "erp-dark", "erp-compact", "is-active", "is-hiding",
  ],
  theme: { extend: {} },
  plugins: [require("daisyui")],
  daisyui: {
    themes: ["corporate"],
    logs: false,
  },
};
