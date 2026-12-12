// "The hunt": how many sightings have come in since the last new Ocean was
// found. Shared by the homepage masthead, contributor pages and the
// contributors table, so they all count the same way.
//
// Sightings are counted in the order they were reported (global_sighting_index
// follows submission order), falling back to the photo timestamp. That matches
// what people experience: a run of reports, then a find.

export interface HuntSighting {
  timestamp: string | Date;
  vehicle_sighting_index?: number | null;
  global_sighting_index?: number | null;
}

export interface HuntStatus<T> {
  /** Sightings reported after the most recent first sighting (all of them if there is none). */
  count: number;
  /** The most recent first sighting, or null if there hasn't been one yet. */
  last: T | null;
}

export function isFirstSighting(s: HuntSighting): boolean {
  return s.vehicle_sighting_index === 1;
}

function reportedOrder(a: HuntSighting, b: HuntSighting): number {
  const ai = a.global_sighting_index, bi = b.global_sighting_index;
  if (ai != null && bi != null && ai !== bi) return ai - bi;
  return new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime();
}

export function huntStatus<T extends HuntSighting>(sightings: T[]): HuntStatus<T> {
  const ordered = [...sightings].sort(reportedOrder);
  for (let i = ordered.length - 1; i >= 0; i--) {
    if (isFirstSighting(ordered[i])) return { count: ordered.length - 1 - i, last: ordered[i] };
  }
  return { count: ordered.length, last: null };
}

/** Every sighting in oceans.json, tagged with its vehicle's VIN and primary plate. */
export function allSightings(vehicles: any[]): any[] {
  return vehicles.flatMap(v => {
    const plate = v.license_plates?.[0]?.license_plate || v.vin;
    return (v.sightings || []).map((s: any) => ({ ...s, vin: v.vin, primary_plate: plate }));
  });
}
