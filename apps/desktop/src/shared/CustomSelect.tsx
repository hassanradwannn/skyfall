import React, { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Search } from "lucide-react";

export interface SelectOption {
  id: string;
  label: string;
  subtitle?: string;
  meta?: string;
  badge?: string;
  badgeReady?: boolean;
}

interface CustomSelectProps {
  value: string;
  options: SelectOption[];
  placeholder?: string;
  searchPlaceholder?: string;
  loading?: boolean;
  searchable?: boolean;
  onChange: (value: string) => void;
}

/**
 * High-contrast matte dark dropdown menu immune to Linux WebKit2GTK white <select> styling.
 * Supports keyboard Esc, outside-click dismiss, status badges, and live filtering.
 */
export const CustomSelect: React.FC<CustomSelectProps> = ({
  value,
  options,
  placeholder = "Select an option…",
  searchPlaceholder = "Filter…",
  loading = false,
  searchable = true,
  onChange,
}) => {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const searchRef = useRef<HTMLInputElement | null>(null);

  const selected = options.find((o) => o.id === value);
  const displayText = loading
    ? "Loading available models…"
    : selected
      ? selected.label
      : value || placeholder;

  const filtered = query.trim()
    ? options.filter(
        (o) =>
          o.label.toLowerCase().includes(query.toLowerCase()) ||
          o.id.toLowerCase().includes(query.toLowerCase()) ||
          (o.subtitle && o.subtitle.toLowerCase().includes(query.toLowerCase())),
      )
    : options;

  useEffect(() => {
    if (!open) return;
    const onOutside = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onOutside);
    document.addEventListener("keydown", onKey);
    if (searchable && options.length > 6) {
      window.setTimeout(() => searchRef.current?.focus(), 20);
    }
    return () => {
      document.removeEventListener("mousedown", onOutside);
      document.removeEventListener("keydown", onKey);
    };
  }, [open, searchable, options.length]);

  return (
    <div className={`sf-cselect ${open ? "open" : ""}`} ref={wrapRef}>
      <button
        type="button"
        className="sf-cselect-trigger"
        onClick={() => {
          setQuery("");
          setOpen((v) => !v);
        }}
        aria-haspopup="listbox"
        aria-expanded={open}
      >
        <span className="sf-cselect-value">{displayText}</span>
        <span className="sf-cselect-opt-right">
          {!loading && selected?.badge && (
            <span className={`sf-prov-badge ${selected.badgeReady ? "ready" : ""}`}>
              <span className={`sf-prov-dot ${selected.badgeReady ? "ready" : ""}`} />
              {selected.badge}
            </span>
          )}
          <ChevronDown size={15} className="sf-cselect-chev" />
        </span>
      </button>

      {open && (
        <div className="sf-cselect-menu" role="listbox">
          {searchable && options.length > 6 && (
            <div className="sf-cselect-search">
              <Search size={13} />
              <input
                ref={searchRef}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={searchPlaceholder}
              />
            </div>
          )}

          <div className="sf-cselect-items">
            {filtered.length === 0 ? (
              <div className="sf-cselect-empty">No matches</div>
            ) : (
              filtered.map((opt) => {
                const isSel = opt.id === value;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    role="option"
                    aria-selected={isSel}
                    className={`sf-cselect-opt ${isSel ? "selected" : ""}`}
                    onClick={() => {
                      onChange(opt.id);
                      setOpen(false);
                    }}
                  >
                    <div className="sf-cselect-opt-main">
                      <span className="sf-cselect-opt-lbl">{opt.label}</span>
                      {opt.subtitle ? (
                        <span className="sf-cselect-opt-id">{opt.subtitle}</span>
                      ) : (
                        opt.label !== opt.id && (
                          <span className="sf-cselect-opt-id">{opt.id}</span>
                        )
                      )}
                    </div>
                    <div className="sf-cselect-opt-right">
                      {opt.badge && (
                        <span className={`sf-prov-badge ${opt.badgeReady ? "ready" : ""}`}>
                          <span className={`sf-prov-dot ${opt.badgeReady ? "ready" : ""}`} />
                          {opt.badge}
                        </span>
                      )}
                      {opt.meta && <span className="sf-cselect-meta">{opt.meta}</span>}
                      {isSel && <Check size={14} className="sf-cselect-check" />}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
};
