interface LoadErrorProps {
  message: string;
  onRetry: () => void;
}

export default function LoadError({ message, onRetry }: LoadErrorProps) {
  return (
    <div role="alert" className="flex items-center justify-between gap-3 px-4 py-2.5 text-sm text-red-700 bg-red-50 border border-red-200 rounded-lg">
      {message}
      <button
        type="button"
        onClick={onRetry}
        className="shrink-0 rounded-lg border border-red-300 bg-white px-3 py-1 text-xs font-medium hover:bg-red-100 transition"
      >
        Try again
      </button>
    </div>
  );
}
