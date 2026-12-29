import axios from "axios";
import { getSession } from "next-auth/react";
import { useOrgStore } from "../store/useOrgStore";

const api = axios.create({
  baseURL: process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000",
  headers: {
    "Content-Type": "application/json",
  },
});

api.interceptors.request.use(
  async (config) => {
    // Read before waiting for the session: a switch in the meantime must not send
    // this request to the other workspace.
    const currentOrg = useOrgStore.getState().currentOrg;

    // 1. Retrieve NextAuth Session Token
    // Note: Fetch session on client-side to minimize unnecessary API blocking
    if (typeof window !== "undefined") {
      const session = await getSession();
      if (session?.user?.backendToken) {
        config.headers.Authorization = `Token ${session.user.backendToken}`;
      }
    }

    // 2. Send the Organization ID that was selected when the request was made
    if (currentOrg?.id) {
      config.headers["X-Organization-ID"] = currentOrg.id;
    }

    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

export default api;