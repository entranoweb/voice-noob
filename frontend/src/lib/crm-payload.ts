export interface ContactFormInput {
  first_name: string;
  last_name: string;
  email: string;
  phone_number: string;
  company_name: string;
  status: string;
  tags: string;
  notes: string;
  workspace_id: string;
}

/**
 * What the backend should receive. A blank optional field is sent as null, not
 * "": the backend validates `email` as an address and `workspace_id` as a UUID,
 * so an empty string is a 422 for a field the form labels optional. On update,
 * null clears the stored value.
 */
export function contactPayload(data: ContactFormInput) {
  const optional = (value: string): string | null => (value.trim() === "" ? null : value.trim());
  return {
    first_name: data.first_name.trim(),
    last_name: optional(data.last_name),
    email: optional(data.email),
    phone_number: data.phone_number.trim(),
    company_name: optional(data.company_name),
    status: data.status,
    tags: optional(data.tags),
    notes: data.notes.trim() === "" ? null : data.notes,
    workspace_id: optional(data.workspace_id),
  };
}
