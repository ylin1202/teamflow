"use client";

import { Fragment } from "react";
import { useOrgStore } from "@/store/useOrgStore";
import LoadError from "./LoadError";

// Pages below this gate can rely on a selected workspace that the API has confirmed.
export default function OrgGate({ children }: { children: React.ReactNode }) {
  const { currentOrg, isLoaded, loadFailed, fetchOrganizations } = useOrgStore();

  if (loadFailed && !isLoaded) {
    return <LoadError message="Could not load your workspaces." onRetry={fetchOrganizations} />;
  }
  if (!isLoaded) return <p className="text-sm text-gray-500">Loading workspace...</p>;
  if (!currentOrg) return <p className="text-sm text-gray-500">You are not a member of any workspace.</p>;

  // The key starts every page from scratch after a switch, so no data of the
  // previous workspace stays visible and its late responses are ignored.
  return <Fragment key={currentOrg.id}>{children}</Fragment>;
}
