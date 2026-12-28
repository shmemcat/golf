import { useEffect, useRef } from "react";
import { ProfileIcon } from "@/components/ProfileIcon";
import type { SpectatorSummary } from "@/lib/golfApi";

function EyeIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <path
        fillRule="evenodd"
        d="M12 4.75C6.5 4.75 2.2 8.2 0.8 11.55C0.65 11.84 0.65 12.16 0.8 12.45C2.2 15.8 6.5 19.25 12 19.25C17.5 19.25 21.8 15.8 23.2 12.45C23.35 12.16 23.35 11.84 23.2 11.55C21.8 8.2 17.5 4.75 12 4.75ZM12 6.8A5.2 5.2 0 1 0 12 17.2A5.2 5.2 0 1 0 12 6.8ZM11.65 8.82A3.2 3.2 0 1 1 8.82 11.65A2 2 0 0 0 11.65 8.82Z"
      />
    </svg>
  );
}

export function SpectatorsBox({
  spectators,
  open,
  onOpenChange,
}: {
  spectators?: SpectatorSummary;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const toggleButton = useRef<HTMLButtonElement>(null);
  const users = spectators?.users ?? [];
  const guestCount = spectators?.guestCount ?? 0;
  const total = users.length + guestCount;

  useEffect(() => {
    if (total === 0 && open) onOpenChange(false);
  }, [total, open, onOpenChange]);

  useEffect(() => {
    if (!open) return;
    const closeOutside = (event: PointerEvent | MouseEvent) => {
      if (container.current && !container.current.contains(event.target as Node)) {
        onOpenChange(false);
      }
    };
    const closeEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onOpenChange(false);
        toggleButton.current?.focus();
      }
    };
    document.addEventListener("pointerdown", closeOutside, true);
    document.addEventListener("click", closeOutside, true);
    document.addEventListener("keydown", closeEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOutside, true);
      document.removeEventListener("click", closeOutside, true);
      document.removeEventListener("keydown", closeEscape);
    };
  }, [open, onOpenChange]);

  if (total === 0) return null;

  const buttonLabel =
    total === 1 ? "1 spectator watching" : `${total} spectators watching`;

  return (
    <div className="golf-spectators" ref={container}>
      <button
        ref={toggleButton}
        type="button"
        className="golf-spectators-toggle"
        aria-label={buttonLabel}
        aria-expanded={open}
        aria-controls="golf-spectators-panel"
        onClick={() => onOpenChange(!open)}
      >
        <EyeIcon className="golf-spectators-eye" />
        <span className="golf-spectators-count">{total}</span>
      </button>
      {open && (
        <div
          id="golf-spectators-panel"
          className="golf-spectators-panel"
          role="region"
          aria-label={`Watching (${total})`}
        >
          <div className="golf-spectators-heading">
            <EyeIcon className="golf-spectators-eye" />
            <span>Watching ({total})</span>
          </div>
          <ul className="golf-spectators-list">
            {users.map((spec, idx) => (
              <li key={`${spec.name}-${idx}`} className="golf-spectators-row">
                <span className="golf-spectators-icon" aria-hidden="true">
                  <ProfileIcon name={spec.icon} />
                </span>
                <span className="golf-spectators-name" title={spec.name}>{spec.name}</span>
                {spec.you && <span className="golf-spectators-you">you</span>}
              </li>
            ))}
            {guestCount > 0 && (
              <li className="golf-spectators-row golf-spectators-guest">
                <span className="golf-spectators-icon" aria-hidden="true">
                  <ProfileIcon name="user" />
                </span>
                <span className="golf-spectators-name">
                  {guestCount === 1 ? "1 guest" : `${guestCount} guests`}
                </span>
              </li>
            )}
          </ul>
        </div>
      )}
    </div>
  );
}
