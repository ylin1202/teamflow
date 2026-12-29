import { create } from "zustand";
import { persist } from "zustand/middleware";
import api from "@/lib/api"; 

export interface Organization {
  id: string;
  name: string;
  slug?: string;
  role?: string;
  plan?: string; // Plan tier field (e.g., 'FREE', 'PRO', 'ENTERPRISE')
}

// Declare fetchOrganizations and clearOrgState in state interface
interface OrgState {
  currentOrg: Organization | null;
  organizations: Organization[];
  isLoaded: boolean;   // The list came from the API since this page was opened
  loadFailed: boolean;
  setCurrentOrg: (org: Organization) => void;
  setOrganizations: (orgs: Organization[]) => void;
  fetchOrganizations: () => Promise<void>; 
  clearOrgState: () => void;              
}

export const useOrgStore = create<OrgState>()(
  persist(
    (set, get) => ({
      currentOrg: null,
      organizations: [],
      isLoaded: false,
      loadFailed: false,

      setCurrentOrg: (org) => set({ currentOrg: org }),

      setOrganizations: (orgs) => set({ organizations: orgs }),

      // Implement organization fetching logic
      fetchOrganizations: async () => {
        set({ loadFailed: false });
        try {
          const res = await api.get<Organization[]>("/api/organizations/me/");
          const orgs = res.data;

          // If no currentOrg is set, or if it is not present in the fetched list, default to the first organization
          const current = get().currentOrg;
          // Otherwise sync it with the latest organization data (e.g., a changed role)
          const selected = orgs.find((o) => o.id === current?.id) ?? orgs[0] ?? null;
          set({ organizations: orgs, currentOrg: selected, isLoaded: true });
        } catch (err) {
          console.error("Failed to fetch organizations:", err);
          set({ loadFailed: true });
        }
      },

      // Reset state upon sign-out
      clearOrgState: () => {
        set({ currentOrg: null, organizations: [], isLoaded: false, loadFailed: false });
      },
    }),
    {
      name: "saas-org-storage", // localStorage key
      partialize: ({ currentOrg, organizations }) => ({ currentOrg, organizations }),
    }
  )
);