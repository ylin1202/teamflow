import { useCallback, useEffect, useState } from "react";

// Loads data when the component opens and again on reload(). `load` has to be stable:
// a new function loads again. After a failed reload the previous data is kept.
export function useLoad<T>(load: () => Promise<T>) {
  const [data, setData] = useState<T | null>(null);
  const [failed, setFailed] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    let outdated = false;
    load()
      .then(
        (result) => {
          if (outdated) return;
          setData(result);
          setFailed(false);
        },
        (err) => {
          if (outdated) return;
          console.error("Failed to load data", err);
          setFailed(true);
        }
      )
      .finally(() => {
        if (!outdated) setIsLoading(false);
      });
    return () => {
      outdated = true;
    };
  }, [load, version]);

  const reload = useCallback(() => {
    setIsLoading(true);
    setVersion((v) => v + 1);
  }, []);

  return { data, setData, failed, isLoading, reload };
}
