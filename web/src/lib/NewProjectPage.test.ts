/* New project's own page: the name, Encrypt when allowed with a long,
 * confirmed password behind the show toggles, the notice that the name
 * itself is not encrypted, a refusal shown with the passwords cleared,
 * Cancel and Escape, and the page for someone who may not create. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { flushSync, mount, tick, unmount } from "svelte";
import NewProjectPage from "./NewProjectPage.svelte";

let component: Record<string, unknown> | null = null;

afterEach(() => {
  if (component !== null) unmount(component);
  component = null;
  document.body.innerHTML = "";
});

function mountPage(props: Record<string, unknown> = {}) {
  const oncreate = vi.fn(async (name: string) => {
    if (name === "bad") throw new Error("Could not create the project: at most 100 projects per user.");
  });
  const oncancel = vi.fn();
  component = mount(NewProjectPage, {
    target: document.body,
    props: { canCreate: true, oncreate, oncancel, ...props },
  });
  flushSync();
  return { oncreate, oncancel };
}

function set(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  flushSync();
}

const nameInput = () => document.querySelector<HTMLInputElement>(".create .field input")!;
const button = (label: string) =>
  [...document.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === label)!;
const submit = () =>
  document.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));

describe("NewProjectPage", () => {
  it("focuses the name and creates a plain project without a password", async () => {
    const { oncreate } = mountPage({ mayEncrypt: true });
    await tick();
    await vi.waitFor(() => expect(document.activeElement).toBe(nameInput()));
    expect(button("Create").disabled).toBe(true);
    set(nameInput(), "  Porch ");
    submit();
    await vi.waitFor(() => expect(oncreate).toHaveBeenCalledWith("Porch", undefined));
  });

  it("offers Encrypt only when allowed", () => {
    mountPage();
    expect(document.querySelector('input[type="checkbox"]')).toBeNull();
  });

  it("Encrypt needs a long, confirmed password and says the name is not encrypted", async () => {
    const { oncreate } = mountPage({ mayEncrypt: true });
    set(nameInput(), "Vault");
    document.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click();
    flushSync();
    const text = document.body.textContent!.replace(/\s+/g, " ");
    expect(text).toContain(
      "The project's name is not encrypted and shows while the project is locked. Its chats and files are encrypted.",
    );
    expect(document.querySelector(".warning")?.textContent?.replace(/\s+/g, " ").trim()).toBe(
      "If you forget this password, nobody can open this project — not even an admin. There's no way to export or decrypt it later.",
    );
    const [pw, confirm] = [...document.querySelectorAll<HTMLInputElement>(".password-fields input")];
    expect([pw.type, confirm.type]).toEqual(["password", "password"]);
    expect([pw.autocomplete, confirm.autocomplete]).toEqual(["new-password", "new-password"]);
    expect(document.querySelectorAll(".password-fields button.toggle")).toHaveLength(2);
    set(pw, "too short");
    expect(button("Create").disabled).toBe(true);
    set(pw, "twelve chars ok");
    set(confirm, "twelve chars no");
    expect(button("Create").disabled).toBe(true);
    set(confirm, "twelve chars ok");
    expect(button("Create").disabled).toBe(false);
    submit();
    await vi.waitFor(() => expect(oncreate).toHaveBeenCalledWith("Vault", "twelve chars ok"));
  });

  it("a refusal is shown; the name stays and the passwords are cleared", async () => {
    mountPage({ mayEncrypt: true });
    set(nameInput(), "bad");
    document.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click();
    flushSync();
    const [pw, confirm] = [...document.querySelectorAll<HTMLInputElement>(".password-fields input")];
    set(pw, "twelve chars ok");
    set(confirm, "twelve chars ok");
    submit();
    await vi.waitFor(() =>
      expect(document.querySelector(".error")?.textContent).toBe(
        "Could not create the project: at most 100 projects per user.",
      ),
    );
    expect(nameInput().value).toBe("bad");
    expect([pw.value, confirm.value]).toEqual(["", ""]);
  });

  it("Cancel and Escape leave the page", () => {
    const { oncancel } = mountPage();
    button("Cancel").click();
    nameInput().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    expect(oncancel).toHaveBeenCalledTimes(2);
  });

  it("someone who may not create projects is told so, with the way back", () => {
    const { oncancel } = mountPage({ canCreate: false });
    expect(document.querySelector("form")).toBeNull();
    expect(document.body.textContent).toContain("Creating projects isn't enabled for you.");
    const back = document.querySelector<HTMLAnchorElement>("a")!;
    expect(back.getAttribute("href")).toBe("/p");
    back.click();
    expect(oncancel).toHaveBeenCalledOnce();
  });
});
