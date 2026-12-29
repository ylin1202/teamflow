import api from "./api";

export interface OrgUsage {
  plan: string;
  current_projects: number;
  max_projects: number;
}

export async function loadUsage() {
  return (await api.get<OrgUsage>("/api/billing/project-usage/")).data;
}
