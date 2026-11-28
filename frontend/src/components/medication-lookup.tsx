"use client";

import { Search } from "lucide-react";
import { useRef, useState } from "react";
import { useLocale } from "@/components/providers";
import { api, type Schema } from "@/lib/api";
import styles from "@/components/doctor/doctor.module.css";

type Medication = Schema<"MedicationEntry">;
type Matches = Schema<"TMTProductMatches">;

export function MedicationLookup({ medication, onRename, onSelect }: {
  medication: Medication;
  onRename: (name: string) => void;
  onSelect: (product: Medication) => void;
}) {
  const { t } = useLocale();
  const [results, setResults] = useState<Matches | null>(null);
  const [error, setError] = useState("");
  const [searching, setSearching] = useState(false);
  const version = useRef(0);

  function changeName(name: string) {
    version.current += 1;
    setSearching(false);
    setResults(null);
    setError("");
    onRename(name);
  }

  async function lookup() {
    const name = medication.name.trim();
    if (!name) return;
    const request = ++version.current;
    setSearching(true);
    setError("");
    setResults(null);
    try {
      const data = await api.get<Matches>(`/medications/catalogue?q=${encodeURIComponent(name)}`);
      if (request === version.current) setResults(data);
    } catch {
      if (request === version.current) setError(t(
        "The catalogue could not be searched. You can retry or keep the documented name as written.",
        "ไม่สามารถค้นหาบัญชียาได้ ลองค้นหาอีกครั้งหรือใช้ชื่อยาตามที่บันทึกไว้",
      ));
    } finally {
      if (request === version.current) setSearching(false);
    }
  }

  return <>
    <div className={styles.searchRow}>
      <label className="field"><span>{t("Medication name", "ชื่อยา")}</span>
        <input required maxLength={120} value={medication.name} onChange={(event) => changeName(event.target.value)} />
      </label>
      <button type="button" className="btn btn-secondary" disabled={!medication.name.trim() || searching} onClick={() => void lookup()}>
        <Search size={16} aria-hidden />{searching ? t("Searching…", "กำลังค้นหา…") : t("Search TMT", "ค้นหา TMT")}
      </button>
    </div>
    {error && <p className="notice" role="status">{error}</p>}
    {results?.products.length === 0 && <p className="muted" role="status">{t("No matching products. Try a generic name or TPU code.", "ไม่พบรายการที่ตรงกัน ลองใช้ชื่อสามัญหรือรหัส TPU")}</p>}
    {!!results?.products.length && (
      <ul className={styles.productResults} aria-label={t("Matching TMT products", "รายการยาที่พบใน TMT")}>
        {results.products.map((product) => (
          <li key={product.tpu}><button type="button" className={styles.productButton} onClick={() => {
            onSelect({
              name: product.label, generic_name: product.generic_name || null, code: product.tpu,
              code_system: "tmt", tmt_release: results.tmt_release,
              label_strength: product.strength || null, dosage_form: product.form || null,
            });
            setResults(null);
          }}>
            <strong>{product.label}</strong>
            <span className="muted">{[product.tpu, product.strength, product.form].filter(Boolean).join(" · ")}</span>
          </button></li>
        ))}
      </ul>
    )}
    {medication.code_system === "tmt" && medication.code && (
      <p className={styles.catalogueTag}><span className="badge">TMT {medication.code}</span>{medication.label_strength}<span>{medication.dosage_form}</span></p>
    )}
  </>;
}
