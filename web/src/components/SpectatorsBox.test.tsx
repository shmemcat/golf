import { useState } from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { SpectatorsBox } from "./SpectatorsBox";
import type { SpectatorSummary } from "@/lib/golfApi";

function Harness({ spectators, initialOpen = false }: { spectators?: SpectatorSummary; initialOpen?: boolean }) {
  const [open, setOpen] = useState(initialOpen);
  return <SpectatorsBox spectators={spectators} open={open} onOpenChange={setOpen} />;
}

it("renders nothing when there are zero spectators", () => {
  const { container, rerender } = render(<Harness />);
  expect(container).toBeEmptyDOMElement();
  rerender(<Harness spectators={{ users: [], guestCount: 0 }} />);
  expect(container).toBeEmptyDOMElement();
});

it("shows the numeric count on the counter button for a single signed-in spectator and opens the popover", () => {
  render(<Harness spectators={{ users: [{ name: "Milo", icon: "cat", you: false }], guestCount: 0 }} />);
  const toggle = screen.getByRole("button", { name: "1 spectator watching" });
  expect(toggle).toHaveTextContent("1");
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("region", { name: /Watching/ })).not.toBeInTheDocument();

  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  const panel = screen.getByRole("region", { name: "Watching (1)" });
  expect(panel).toHaveTextContent("Watching (1)");
  expect(panel).toHaveTextContent("Milo");
  expect(panel).not.toHaveTextContent("you");
  expect(panel).not.toHaveTextContent(/guest/i);
  expect(panel).not.toHaveTextContent(/signed out/i);
  expect(panel.querySelector(".golf-spectators-icon svg")).toBeInTheDocument();
});

it("shows a numeric count for guests and mixed spectators, marks you, and omits signed-out wording", () => {
  const { rerender } = render(<Harness spectators={{ users: [], guestCount: 1 }} initialOpen />);
  expect(screen.getByRole("button", { name: "1 spectator watching" })).toHaveTextContent("1");
  let panel = screen.getByRole("region", { name: "Watching (1)" });
  expect(panel).toHaveTextContent("1 guest");
  expect(panel).not.toHaveTextContent(/signed out/i);

  rerender(
    <Harness
      spectators={{
        users: [
          { name: "Emily", icon: "cat", you: true },
          { name: "Alex", icon: "dog", you: false },
        ],
        guestCount: 2,
      }}
      initialOpen
    />,
  );
  expect(screen.getByRole("button", { name: "4 spectators watching" })).toHaveTextContent("4");
  panel = screen.getByRole("region", { name: "Watching (4)" });
  const rows = within(panel).getAllByRole("listitem");
  expect(rows).toHaveLength(3);
  expect(rows[0]).toHaveTextContent("Emily");
  expect(rows[0]).toHaveTextContent("you");
  expect(rows[1]).toHaveTextContent("Alex");
  expect(rows[1]).not.toHaveTextContent("you");
  expect(rows[2]).toHaveTextContent("2 guests");
  expect(panel).not.toHaveTextContent(/signed out/i);
});

it("closes on outside pointerdown and Escape", () => {
  render(
    <div>
      <button type="button">Outside</button>
      <Harness spectators={{ users: [{ name: "Milo", icon: "cat" }], guestCount: 0 }} />
    </div>,
  );
  const toggle = screen.getByRole("button", { name: "1 spectator watching" });
  fireEvent.click(toggle);
  expect(screen.getByRole("region", { name: "Watching (1)" })).toBeInTheDocument();

  fireEvent.pointerDown(screen.getByRole("button", { name: "Outside" }));
  expect(screen.queryByRole("region", { name: "Watching (1)" })).not.toBeInTheDocument();

  fireEvent.click(toggle);
  expect(screen.getByRole("region", { name: "Watching (1)" })).toBeInTheDocument();
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("region", { name: "Watching (1)" })).not.toBeInTheDocument();
  expect(toggle).toHaveFocus();
});
