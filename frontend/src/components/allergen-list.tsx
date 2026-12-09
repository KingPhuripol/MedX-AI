import type { Schema, Translate } from '@/lib/api';
import { allergenDetail, allergenLabel, isSevereAllergy } from '@/lib/medication-evidence';

/** One badge per recorded allergen. Severe and life-threatening reactions use the danger tone. */
export function AllergenList({ item, t, label }: { item: Schema<'AllergyHistory'>; t: Translate; label?: string }) {
  if (!item.allergens?.length) return null;
  return <ul className="allergen-list" aria-label={label}>
    {item.allergens.map((name) => <li key={name} className={isSevereAllergy(allergenDetail(item, name)) ? 'badge badge-danger' : 'badge'}>
      {allergenLabel(item, name, t)}
    </li>)}
  </ul>;
}
