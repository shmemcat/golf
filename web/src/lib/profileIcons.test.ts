import { expect, it } from "vitest";
import { faUser } from "@fortawesome/pro-solid-svg-icons/faUser";
import { PROFILE_ICONS, getProfileIcon } from "./profileIcons";

it("includes seal and unicorn icons matching Cards accounts", () => {
  const keys = new Set(PROFILE_ICONS.map(entry => entry.key));
  expect(keys.has("seal")).toBe(true);
  expect(keys.has("unicorn")).toBe(true);
  expect(getProfileIcon("seal")).not.toBe(faUser);
  expect(getProfileIcon("unicorn")).not.toBe(faUser);
});
