// A patient condition whose ICD-10 code has been retired can't be assessed: Canvas refuses
// the Assess. The endpoint still lists it (it can be resolved or linked to an order), so
// anything that turns a condition into an Assess skips it.
export function assessableConditions(conditions) {
  return (conditions || []).filter(c => c && !c.retired);
}
