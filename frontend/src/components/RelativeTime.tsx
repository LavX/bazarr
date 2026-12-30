import { FunctionComponent, useEffect, useState } from "react";
import { formatRelativeTime } from "@/utilities/time";

interface RelativeTimeProps {
  date: string | number | Date;
  minPeriod?: number;
}

function toTimestampMs(date: string | number | Date): number {
  if (date instanceof Date) return date.getTime();
  if (typeof date === "number") return date;
  return Date.parse(date);
}

const RelativeTime: FunctionComponent<RelativeTimeProps> = ({
  date,
  minPeriod = 5,
}) => {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const targetMs = toTimestampMs(date);

  useEffect(() => {
    if (!Number.isFinite(targetMs)) return;

    const intervalMs = Math.max(1, minPeriod) * 1000;
    let timer: number | undefined;

    const start = () => {
      if (timer !== undefined) return;
      timer = window.setInterval(() => setNowMs(Date.now()), intervalMs);
    };

    const stop = () => {
      if (timer === undefined) return;
      window.clearInterval(timer);
      timer = undefined;
    };

    const handleVisibility = () => {
      if (document.hidden) {
        stop();
      } else {
        setNowMs(Date.now());
        start();
      }
    };

    if (!document.hidden) {
      start();
    }
    document.addEventListener("visibilitychange", handleVisibility);

    return () => {
      stop();
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [targetMs, minPeriod]);

  if (!Number.isFinite(targetMs)) {
    return null;
  }

  const resolvedDate = new Date(targetMs);
  return (
    <time
      dateTime={resolvedDate.toISOString()}
      title={resolvedDate.toLocaleString()}
    >
      {formatRelativeTime(targetMs, nowMs)}
    </time>
  );
};

export default RelativeTime;
