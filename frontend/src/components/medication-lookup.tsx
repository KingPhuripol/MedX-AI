"use client";

import { type KeyboardEvent, useEffect, useId, useState } from "react";
import { useLocale } from "@/components/providers";
import { api, type Schema } from "@/lib/api";
import styles from "@/components/doctor/doctor.module.css";

type Medication = Schema<"MedicationEntry">;
type Matches = Schema<"TMTProductMatches">;
type Product = Matches["products"][number];
type Lookup = { query: string; data?: Matches; failed?: boolean };

const MIN_CHARACTERS = 2;
const DEBOUNCE_MS = 250;
const MAX_QUERY = 120;

/** Type-ahead TMT lookup: candidates appear while staff type, and staff pick the exact product. */
export function MedicationLookup({ medication, onRename, onSelect }: {
  medication: Medication;
  onRename: (name: string) => void;
  onSelect: (product: Medication) => void;
}) {
  const { t } = useLocale();
  const listId = useId();
  const [open, setOpen] = useState(false);
  const [lookup, setLookup] = useState<Lookup | null>(null);
  const [active, setActive] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const query = medication.name.trim().slice(0, MAX_QUERY);
  const selected = medication.code_system === "tmt" && !!medication.code;
  const searchable = open && !selected && query.length >= MIN_CHARACTERS;

  useEffect(() => {
    if (!searchable) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      api.get<Matches>(`/medications/catalogue?q=${encodeURIComponent(query)}`, controller.signal)
        .then((data) => { setLookup({ query, data }); setActive(0); })
        .catch(() => { if (!controller.signal.aborted) setLookup({ query, failed: true }); });
    }, DEBOUNCE_MS);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [searchable, query, attempt]);

  // Keep the last answer on screen while the next one loads, so the list doesn't flicker on each keystroke.
  const current = searchable ? lookup : null;
  const loading = searchable && lookup?.query !== query;
  const products = current?.data?.products ?? [];
  const showList = products.length > 0;
  const optionId = (index: number) => `${listId}-option-${index}`;

  function choose(product: Product) {
    if (!current?.data) return;
    onSelect({
      name: product.label, generic_name: product.generic_name || null, code: product.tpu,
      code_system: "tmt", tmt_release: current.data.tmt_release,
      label_strength: product.strength || null, dosage_form: product.form || null,
    });
    setOpen(false);
  }

  function keyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Escape" && open) {
      event.preventDefault();
      setOpen(false);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) return setOpen(true);
      if (!products.length) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((index) => (index + step + products.length) % products.length);
    } else if (event.key === "Enter" && showList) {
      event.preventDefault();
      choose(products[Math.min(active, products.length - 1)]);
    }
  }

  const status = !searchable ? null
    : loading ? (products.length ? null : t("Searching…", "กำลังค้นหา…"))
      : current?.data && products.length === 0
        ? t("No matching products. Try a generic name or TPU code.", "ไม่พบรายการที่ตรงกัน ลองใช้ชื่อสามัญหรือรหัส TPU")
        : null;

  return <div className={styles.lookup}>
    <label className="field"><span>{t("Medication name", "ชื่อยา")}</span>
      <input required maxLength={300} value={medication.name} autoComplete="off" spellCheck={false}
        role="combobox" aria-autocomplete="list" aria-expanded={showList} aria-controls={listId}
        aria-activedescendant={showList ? optionId(Math.min(active, products.length - 1)) : undefined}
        placeholder={t("Type a brand, generic or TPU code", "พิมพ์ชื่อการค้า ชื่อสามัญ หรือรหัส TPU")}
        onChange={(event) => { setOpen(true); onRename(event.target.value); }}
        onFocus={() => setOpen(true)} onBlur={() => setOpen(false)} onKeyDown={keyDown} />
    </label>
    {current?.failed && !loading && <p className="notice" role="status">
      {t("The catalogue could not be searched. You can retry or keep the documented name as written.",
        "ไม่สามารถค้นหาบัญชียาได้ ลองค้นหาอีกครั้งหรือใช้ชื่อยาตามที่บันทึกไว้")}
      <button type="button" className="btn btn-secondary" onMouseDown={(event) => event.preventDefault()}
        onClick={() => setAttempt((value) => value + 1)}>{t("Retry", "ลองอีกครั้ง")}</button>
    </p>}
    {status && <p className="muted" role="status">{status}</p>}
    <ul id={listId} role="listbox" hidden={!showList} className={styles.productResults}
      aria-label={t("Matching TMT products", "รายการยาที่พบใน TMT")}>
      {products.map((product, index) => (
        <li key={product.tpu} id={optionId(index)} role="option" aria-selected={index === active}
          className={styles.productOption} onMouseDown={(event) => event.preventDefault()}
          onMouseEnter={() => setActive(index)} onClick={() => choose(product)}>
          <strong>{product.label}</strong>
          <span className="muted">{[`TPU ${product.tpu}`, product.strength, product.form].filter(Boolean).join(" · ")}</span>
        </li>
      ))}
    </ul>
    {selected && (
      <p className={styles.catalogueTag}><span className="badge">TMT {medication.code}</span>{medication.label_strength}<span>{medication.dosage_form}</span></p>
    )}
  </div>;
}
