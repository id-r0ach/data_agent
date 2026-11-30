"""Дизайн-система CODELINK Data-Agent для Streamlit: цвета, типографика, SVG-логотип и карточки."""

from __future__ import annotations

import html
from typing import Literal

import streamlit as st

# Оригинальный пиксельный логотип CODELINK из дизайн-макета.
CODELINK_LOGO_SVG = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" shape-rendering="crispEdges">
  <rect width="64" height="64" rx="14" fill="#229CFA"/>
  <path fill="#FFFFFF" d="M18 14h10v2H18zm-2 2h2v2h-2zm12 0h2v2h-2zm-14 2h2v8h-2zm2 8h2v2h-2zm12 0h2v2h-2zm-10 2h10v2H18z"/>
  <path fill="#FFFFFF" d="M38 14h8v2h-8zm-2 2h12v2H36zm-2 2h4v2h-4zm6 0h4v2h-4zm6 0h4v2h-4zm-12 2h2v4h-2zm4 0h2v2h-2zm4 0h2v2h-2zm4 0h2v4h-2zm-10 2h6v2h-6zm-2 2h4v2h-4zm6 0h4v2h-4zm6 0h4v2h-4zm-10 2h12v2H36zm2 2h8v2h-8z"/>
  <path fill="#FFFFFF" d="M16 34h10v2H16zm0 2h2v10h-2zm10 0h2v2h-2zm2 2h2v6h-2zm-2 6h2v2h-2zm-10 2h10v2H16z"/>
  <path fill="#FFFFFF" d="M36 34h12v2H36zm0 2h2v4h-2zm0 4h10v2H36zm0 2h2v4h-2zm0 4h12v2H36z"/>
  <path fill="#FFFFFF" d="M23 51h1v4h3v1h-4zm6 0h1v5h-1zm3 0h1v1h1v1h1v1h1v-3h1v5h-1v-1h-1v-1h-1v-1h-1v3h-1zm7 0h1v2h1v-1h1v-1h1v1h-1v1h-1v1h1v1h1v1h-1v-1h-1v-1h-1v2h-1z"/>
</svg>
""".strip()


def logo_svg(size: int = 34) -> str:
    """Возвращает inline SVG логотипа CODELINK заданного размера."""
    return CODELINK_LOGO_SVG.replace(
        "<svg ",
        f'<svg width="{size}" height="{size}" style="display:block;flex-shrink:0;" ',
        1,
    )


def inject_codelink_css() -> None:
    """Подключает глобальные CSS-переменные и стили CODELINK в Streamlit."""
    st.markdown(
        """
<style>
:root {
  --brand-primary: #229CFA;
  --brand-primary-hover: #1889E3;
  --brand-cobalt: #0B3EF5;
  --brand-sky: #51B5F4;
  --surface-canvas: #FFFFFF;
  --surface-sidebar: #F6FAFF;
  --surface-soft-blue: #EEF7FF;
  --surface-hover-blue: #E0F2FE;
  --border-subtle: #E2EEFA;
  --border-accent: #CBE5FF;
  --text-primary: #0F172A;
  --text-secondary: #475569;
  --text-muted: #64748B;
  --status-warning: #D97706;
  --status-warning-bg: #FFFBEB;
  --status-warning-border: #FDE68A;
  --status-danger: #DC2626;
  --status-danger-bg: #FEF2F2;
  --status-danger-border: #FECACA;
  --status-success: #059669;
  --status-success-bg: #ECFDF5;
  --status-success-border: #A7F3D0;
  --font-heading: 'Oswald', 'Arial Narrow', 'Segoe UI', sans-serif;
  --font-body: 'Manrope', 'Segoe UI', system-ui, -apple-system, sans-serif;
  --font-mono: 'JetBrains Mono', 'Fira Code', 'Consolas', monospace;
}

html, body, [data-testid="stAppViewContainer"] {
  font-family: var(--font-body);
  color: var(--text-primary);
  background-color: var(--surface-canvas);
  font-variant-numeric: tabular-nums;
}

/* Основная область и уменьшенные отступы для плотного workspace */
[data-testid="stAppViewContainer"] > .main .block-container {
  padding-top: 3.2rem;
  padding-bottom: 2.5rem;
  max-width: 1280px;
}

[data-testid="stHeader"] {
  background: rgba(255, 255, 255, 0.92);
}

[data-testid="stAppDeployButton"],
.stAppDeployButton {
  display: none !important;
}

/* Боковая панель */
[data-testid="stSidebar"] {
  background-color: var(--surface-sidebar);
  border-right: 1px solid var(--border-subtle);
}

[data-testid="stSidebar"] [data-testid="stSidebarContent"] {
  padding-top: 1rem;
}

/* Кнопки */
.stButton > button {
  border-radius: 10px;
  font-family: var(--font-body);
  font-weight: 600;
  font-size: 13px;
  border: 1px solid var(--border-accent);
  background-color: var(--surface-soft-blue);
  color: var(--brand-cobalt);
  transition: all 0.15s ease;
}

.stButton > button:hover {
  background-color: var(--surface-hover-blue);
  border-color: var(--brand-sky);
  color: var(--brand-cobalt);
}

.stButton > button[kind="primary"] {
  background-color: var(--brand-primary);
  border-color: var(--brand-primary);
  color: #FFFFFF;
  box-shadow: 0 2px 8px rgba(34, 156, 250, 0.22);
}

.stButton > button[kind="primary"]:hover {
  background-color: var(--brand-primary-hover);
  border-color: var(--brand-primary-hover);
  color: #FFFFFF;
}

[data-testid="stDownloadButton"] > button {
  border-radius: 999px;
  font-size: 12.5px;
  font-weight: 600;
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  color: var(--brand-cobalt);
}

/* Инпуты и селекты */
[data-testid="stTextInput"] input,
[data-testid="stSelectbox"] > div > div {
  border-radius: 10px;
  border-color: var(--border-accent);
  background-color: #FFFFFF;
  font-size: 13px;
}

/* Брендинг в сайдбаре */
.cl-brand-header {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
}

.cl-brand-title {
  font-family: var(--font-heading);
  font-size: 20px;
  font-weight: 600;
  letter-spacing: 0.03em;
  line-height: 1.05;
  color: var(--text-primary);
}

.cl-brand-subtitle {
  font-size: 11px;
  color: var(--text-muted);
  margin-top: 2px;
}

.cl-sidebar-section {
  font-size: 10.5px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
  margin: 14px 0 6px 2px;
}

.cl-source-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 5px 10px;
  margin: 2px 0 6px;
  border-radius: 9px;
  background-color: #FFFFFF;
  border: 1px solid var(--border-subtle);
  font-size: 11.5px;
  color: var(--text-secondary);
}

.cl-sidebar-footer {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 10px;
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  font-size: 11.5px;
  color: var(--text-secondary);
  line-height: 1.45;
}

/* Бейджи и пилюли */
.cl-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 11px;
  border-radius: 999px;
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  color: var(--brand-cobalt);
  font-size: 11.5px;
  font-weight: 700;
  white-space: nowrap;
}

.cl-pill.solid {
  background-color: var(--brand-primary);
  border-color: var(--brand-primary);
  color: #FFFFFF;
}

.cl-pill.danger {
  background-color: var(--status-danger-bg);
  border-color: var(--status-danger-border);
  color: var(--status-danger);
}

.cl-pill.warning {
  background-color: var(--status-warning-bg);
  border-color: var(--status-warning-border);
  color: var(--status-warning);
}

.cl-pill.success {
  background-color: var(--status-success-bg);
  border-color: var(--status-success-border);
  color: var(--status-success);
}

/* Верхняя панель */
.cl-topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 16px;
  margin-bottom: 12px;
  border-radius: 14px;
  background-color: var(--surface-sidebar);
  border: 1px solid var(--border-subtle);
}

.cl-topbar-left {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

.cl-topbar-meta {
  font-size: 12px;
  color: var(--text-muted);
}

/* Экран приветствия */
.cl-welcome-wrap {
  max-width: 780px;
  width: 100%;
  margin: 14px auto 10px;
  text-align: center !important;
}

.cl-welcome-logo {
  display: flex;
  justify-content: center;
  margin-bottom: 12px;
}

.cl-welcome-title,
[data-testid="stMarkdownContainer"] h1.cl-welcome-title {
  font-family: var(--font-heading);
  font-size: 28px;
  font-weight: 600;
  letter-spacing: 0.03em;
  color: var(--text-primary);
  text-align: center !important;
  margin: 0 0 6px;
}

.cl-welcome-desc,
[data-testid="stMarkdownContainer"] p.cl-welcome-desc {
  font-size: 14px;
  color: var(--text-secondary);
  line-height: 1.55;
  max-width: 610px;
  margin: 0 auto 14px !important;
  text-align: center !important;
}

.cl-preset-card {
  padding: 14px 16px;
  border-radius: 14px;
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  text-align: left;
  margin-bottom: 8px;
}

.cl-preset-card.cobalt {
  background-color: #F4F7FF;
  border-color: #C7D7FE;
}

.cl-preset-card.danger {
  background-color: var(--status-danger-bg);
  border-color: var(--status-danger-border);
}

.cl-preset-tag {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: var(--brand-primary);
  margin-bottom: 4px;
}

.cl-preset-card.cobalt .cl-preset-tag {
  color: var(--brand-cobalt);
}

.cl-preset-card.danger .cl-preset-tag {
  color: var(--status-danger);
}

.cl-preset-title {
  font-size: 14px;
  font-weight: 700;
  color: var(--text-primary);
  margin-bottom: 3px;
}

.cl-preset-sub {
  font-size: 12.5px;
  color: var(--text-secondary);
  line-height: 1.4;
}

/* Сообщения чата */
[data-testid="stChatMessage"] {
  background-color: transparent;
  padding: 0.35rem 0;
}

.cl-user-bubble {
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  color: var(--text-primary);
  padding: 11px 16px;
  border-radius: 16px 16px 4px 16px;
  font-size: 14px;
  font-weight: 500;
  line-height: 1.5;
  display: inline-block;
  max-width: 100%;
}

/* Блок шагов Harness */
.cl-harness-box {
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  border-radius: 12px;
  padding: 10px 14px;
  font-size: 12.5px;
  margin-bottom: 10px;
}

.cl-harness-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-weight: 700;
  color: var(--brand-cobalt);
}

.cl-harness-timing {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.cl-harness-steps {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.cl-step-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  background-color: #FFFFFF;
  border: 1px solid var(--border-accent);
  border-radius: 7px;
  padding: 3px 9px;
  font-size: 11.5px;
  color: #334155;
}

.cl-step-pill.ok {
  border-color: var(--brand-primary);
  color: var(--brand-cobalt);
  font-weight: 600;
}

.cl-step-pill.repaired {
  border-color: var(--status-warning-border);
  background-color: var(--status-warning-bg);
  color: var(--status-warning);
  font-weight: 600;
}

.cl-step-pill.failed {
  border-color: var(--status-danger-border);
  background-color: var(--status-danger-bg);
  color: var(--status-danger);
  font-weight: 600;
}

/* Карточка отчёта */
.cl-report-card {
  border: 1px solid var(--border-subtle);
  border-radius: 16px;
  padding: 16px 18px;
  background-color: #FFFFFF;
  box-shadow: 0 2px 10px rgba(15, 23, 42, 0.03);
  margin-bottom: 10px;
}

.cl-section-title {
  font-family: var(--font-heading);
  font-size: 16px;
  font-weight: 600;
  letter-spacing: 0.03em;
  text-transform: uppercase;
  color: var(--text-primary);
  margin: 4px 0 8px;
}

.cl-summary-list {
  margin: 0 0 10px;
  padding-left: 18px;
  font-size: 13.5px;
  line-height: 1.55;
  color: var(--text-primary);
}

.cl-summary-list li {
  margin-bottom: 4px;
}

.cl-hypothesis-badge {
  display: inline-flex;
  align-items: center;
  background-color: var(--brand-sky);
  color: #FFFFFF;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  padding: 2px 8px;
  border-radius: 999px;
  margin-right: 6px;
  vertical-align: middle;
}

.cl-kpi-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin: 12px 0 14px;
}

@media (max-width: 820px) {
  .cl-kpi-grid {
    grid-template-columns: 1fr;
  }
}

.cl-kpi-card {
  background-color: var(--surface-soft-blue);
  border: 1px solid var(--border-accent);
  border-radius: 12px;
  padding: 10px 13px;
}

.cl-kpi-label {
  font-size: 11.5px;
  color: var(--text-secondary);
  margin-bottom: 2px;
}

.cl-kpi-value {
  font-family: var(--font-heading);
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary);
  line-height: 1.2;
}

.cl-kpi-value.primary { color: var(--brand-primary); }
.cl-kpi-value.cobalt { color: var(--brand-cobalt); }
.cl-kpi-value.danger { color: var(--status-danger); }
.cl-kpi-value.warning { color: var(--status-warning); }

.cl-panel-box {
  border: 1px solid var(--border-subtle);
  border-radius: 12px;
  padding: 10px 12px;
  background-color: #FFFFFF;
  margin-bottom: 8px;
}

.cl-panel-title {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-primary);
  margin-bottom: 6px;
}

/* HITL и карточки отказов/предупреждений */
.cl-hitl-card {
  background-color: var(--surface-soft-blue);
  border: 1.5px solid var(--brand-sky);
  border-radius: 16px;
  padding: 16px 18px;
  margin-bottom: 10px;
}

.cl-alert-card {
  border-radius: 16px;
  padding: 16px 18px;
  margin-bottom: 10px;
}

.cl-alert-card.danger {
  background-color: var(--status-danger-bg);
  border: 1.5px solid var(--status-danger-border);
}

.cl-alert-card.warning {
  background-color: var(--status-warning-bg);
  border: 1.5px solid var(--status-warning-border);
}

.cl-card-kicker {
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  margin-bottom: 6px;
}

.cl-card-kicker.cobalt { color: var(--brand-cobalt); }
.cl-card-kicker.danger { color: var(--status-danger); }
.cl-card-kicker.warning { color: var(--status-warning); }

/* Инспектор */
.cl-inspector-panel {
  background-color: var(--surface-sidebar);
  border: 1px solid var(--border-subtle);
  border-radius: 14px;
  padding: 14px;
}

.cl-inspector-card {
  background-color: #FFFFFF;
  border: 1px solid var(--border-accent);
  border-radius: 12px;
  padding: 12px;
  font-size: 12.5px;
  margin-bottom: 10px;
}

.cl-progress-track {
  height: 6px;
  background-color: var(--border-subtle);
  border-radius: 4px;
  overflow: hidden;
  margin: 5px 0 10px;
}

.cl-progress-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--brand-primary), var(--brand-sky));
}

.cl-mono-box {
  background-color: #F8FBFF;
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 8px 10px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--text-primary);
}

/* Заголовок страниц */
.cl-page-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}

.cl-page-title {
  font-family: var(--font-heading);
  font-size: 24px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--text-primary);
  margin: 0;
}

.cl-page-sub {
  font-size: 13px;
  color: var(--text-secondary);
  margin-top: 2px;
}

/* Поле ввода чата */
[data-testid="stChatInput"] {
  border-radius: 14px;
  border: 1.5px solid var(--brand-sky);
  box-shadow: 0 4px 16px rgba(34, 156, 250, 0.08);
}

[data-testid="stExpander"] {
  border: 1px solid var(--border-subtle);
  border-radius: 12px;
  background-color: #FFFFFF;
}
</style>
        """,
        unsafe_allow_html=True,
    )


def render_page_header(title: str, subtitle: str | None = None, badge: str | None = None) -> None:
    """Единый заголовок страницы в стилистике CODELINK."""
    badge_html = f'<span class="cl-pill">{html.escape(badge)}</span>' if badge else ""
    sub_html = f'<div class="cl-page-sub">{html.escape(subtitle)}</div>' if subtitle else ""
    st.markdown(
        f'<div class="cl-page-header"><div><h1 class="cl-page-title">{html.escape(title)}</h1>{sub_html}</div>{badge_html}</div>',
        unsafe_allow_html=True,
    )


def render_kpi_strip(items: list[tuple[str, str, Literal["", "primary", "cobalt", "danger", "warning"]]]) -> None:
    """Отрисовывает ряд из KPI-карточек (без вычислений — только готовые строки)."""
    cards_html = "".join(
        f'<div class="cl-kpi-card">'
        f'<div class="cl-kpi-label">{html.escape(label)}</div>'
        f'<div class="cl-kpi-value {tone}">{html.escape(value)}</div>'
        f"</div>"
        for label, value, tone in items
    )
    st.markdown(f'<div class="cl-kpi-grid">{cards_html}</div>', unsafe_allow_html=True)


__all__ = [
    "CODELINK_LOGO_SVG",
    "inject_codelink_css",
    "logo_svg",
    "render_kpi_strip",
    "render_page_header",
]
