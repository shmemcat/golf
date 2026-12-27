import type { CSSProperties } from "react";
import { asset } from "@/lib/assets";

export function GolfLogo({
  size = 300,
  variant = "display",
  style,
}: {
  size?: number;
  style?: CSSProperties;
  variant?: "display" | "brand";
}) {
  return (
    <div
      className="golf-logo"
      aria-hidden="true"
      style={{ width: size, height: size, ...style }}
    >
      {variant === "brand" ? (
        <svg
          viewBox="0 -32 512 544"
          style={{
            width: "100%",
            height: "100%",
            display: "block",
            overflow: "visible",
          }}
        >
          <path
            className="golf-brand-green"
            fill="currentColor"
            fillRule="evenodd"
            d="M512 400a256 112 0 1 0-512 0 256 112 0 1 0 512 0ZM288 384a64 32 0 1 1-128 0 64 32 0 1 1 128 0Z"
          />
          <path
            className="golf-brand-flag"
            fill="var(--nav-logo-flag, #ae7b78)"
            d="M128-32L416 96 176 202.7V408H128Z"
          />
        </svg>
      ) : (
        <svg
          viewBox="0 0 512 512"
          style={{
            width: "100%",
            height: "100%",
            display: "block",
            overflow: "visible",
          }}
        >
          <use href={`${asset("icons/golf.svg")}#golf-mark`} />
        </svg>
      )}
    </div>
  );
}
