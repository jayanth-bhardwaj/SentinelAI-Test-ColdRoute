import { formatLocalTime, formatTempC } from "./api";
import type { ReadingPoint } from "./types";

interface Props {
  readings: ReadingPoint[];
  lowMc: number;
  highMc: number;
  missingRanges: { from_seq: number; to_seq: number }[];
}

export function TempChart({ readings, lowMc, highMc, missingRanges }: Props) {
  if (readings.length === 0) {
    return (
      <div className="banner banner-info" role="status">
        No readings recorded yet for this trip.
      </div>
    );
  }

  const width = 760;
  const height = 240;
  const padL = 52;
  const padR = 20;
  const padT = 18;
  const padB = 34;

  const times = readings.map((r) => new Date(r.observed_at).getTime());
  const minT = Math.min(...times);
  const maxT = Math.max(...times);
  const spanT = Math.max(1000, maxT - minT);

  const temps = readings.map((r) => r.temp_mc);
  const minY = Math.min(lowMc - 1000, ...temps) - 500;
  const maxY = Math.max(highMc + 1000, ...temps) + 500;
  const spanY = Math.max(1000, maxY - minY);

  const xOf = (t: number) => padL + ((t - minT) / spanT) * (width - padL - padR);
  const yOf = (mc: number) => height - padB - ((mc - minY) / spanY) * (height - padT - padB);

  // Split polyline across sequence gaps so missing data stays visibly discontinuous
  const segments: ReadingPoint[][] = [];
  let current: ReadingPoint[] = [];
  const sorted = [...readings].sort((a, b) => a.seq - b.seq);
  for (const pt of sorted) {
    if (current.length > 0 && pt.seq !== current[current.length - 1].seq + 1) {
      segments.push(current);
      current = [];
    }
    current.push(pt);
  }
  if (current.length > 0) segments.push(current);

  const yHigh = yOf(highMc);
  const yLow = yOf(lowMc);

  return (
    <div>
      <svg
        role="img"
        aria-label={`Temperature chart from ${formatLocalTime(sorted[0].observed_at)} to ${formatLocalTime(sorted[sorted.length - 1].observed_at)}, safe range ${formatTempC(lowMc)} to ${formatTempC(highMc)}`}
        viewBox={`0 0 ${width} ${height}`}
        style={{ width: "100%", height: "auto", background: "#fff", border: "1px solid #d7dee8", borderRadius: 6 }}
      >
        {/* Shaded safe range band */}
        <rect
          x={padL}
          y={yHigh}
          width={width - padL - padR}
          height={Math.max(2, yLow - yHigh)}
          fill="#e6f4ea"
          opacity="0.85"
        />
        <line x1={padL} y1={yHigh} x2={width - padR} y2={yHigh} stroke="#1b7f46" strokeDasharray="4 3" />
        <line x1={padL} y1={yLow} x2={width - padR} y2={yLow} stroke="#1b7f46" strokeDasharray="4 3" />
        <text x={padL - 6} y={yHigh + 4} textAnchor="end" fontSize="11" fill="#135e32">
          {(highMc / 1000).toFixed(1)}C
        </text>
        <text x={padL - 6} y={yLow + 4} textAnchor="end" fontSize="11" fill="#135e32">
          {(lowMc / 1000).toFixed(1)}C
        </text>

        {/* Axes */}
        <line x1={padL} y1={padT} x2={padL} y2={height - padB} stroke="#94a3b8" />
        <line x1={padL} y1={height - padB} x2={width - padR} y2={height - padB} stroke="#94a3b8" />

        {/* Data segments broken at gaps */}
        {segments.map((seg, idx) => (
          <polyline
            key={idx}
            fill="none"
            stroke="#0f4c81"
            strokeWidth="2.2"
            points={seg
              .map((pt) => `${xOf(new Date(pt.observed_at).getTime()).toFixed(1)},${yOf(pt.temp_mc).toFixed(1)}`)
              .join(" ")}
          />
        ))}

        {/* Individual sample markers */}
        {sorted.map((pt) => {
          const out = pt.temp_mc > highMc || pt.temp_mc < lowMc;
          return (
            <circle
              key={pt.id}
              cx={xOf(new Date(pt.observed_at).getTime())}
              cy={yOf(pt.temp_mc)}
              r={out ? 4.2 : 3}
              fill={out ? "#b42318" : pt.delayed ? "#b45309" : "#0f4c81"}
            >
              <title>{`seq ${pt.seq} · ${formatTempC(pt.temp_mc)} · obs ${pt.observed_at}${pt.delayed ? " (delayed)" : ""}`}</title>
            </circle>
          );
        })}

        <text x={padL} y={height - 10} fontSize="10" fill="#526277">
          {formatLocalTime(sorted[0].observed_at)}
        </text>
        <text x={width - padR} y={height - 10} textAnchor="end" fontSize="10" fill="#526277">
          {formatLocalTime(sorted[sorted.length - 1].observed_at)}
        </text>
      </svg>

      {missingRanges.length > 0 && (
        <div className="banner banner-warn" role="status" style={{ marginTop: "0.5rem" }}>
          Missing sequence intervals:{" "}
          {missingRanges.map((r) => `${r.from_seq}–${r.to_seq}`).join(", ")}
        </div>
      )}
    </div>
  );
}
