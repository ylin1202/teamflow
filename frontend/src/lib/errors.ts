import { isAxiosError } from "axios";

// The reason given by the API, or the fallback if there is none.
export function apiErrorMessage(err: unknown, fallback: string) {
  if (!isAxiosError<{ detail?: string; error?: string }>(err)) return fallback;
  return err.response?.data?.detail || err.response?.data?.error || fallback;
}
