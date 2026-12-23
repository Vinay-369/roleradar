// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { AuthProvider } from "../src/context/AuthProvider";
import { ThemeProvider } from "../src/context/ThemeProvider";
import { AppShell } from "../src/components/layout/AppShell";
import { ResumePreviewModal } from "../src/components/resume/ResumePreviewModal";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function workspace() {
  const desktop = Object.assign(new EventTarget(), { matches: false });
  vi.stubGlobal("matchMedia", () => desktop);
  render(
    <MemoryRouter>
      <AuthProvider>
        <ThemeProvider><AppShell /></ThemeProvider>
      </AuthProvider>
    </MemoryRouter>,
  );
  return { desktop, trigger: screen.getByLabelText("Open navigation menu") };
}

test("the mobile drawer takes focus, disables the background and restores focus on Escape", async () => {
  const user = userEvent.setup();
  const { trigger } = workspace();
  const content = screen.getByRole("main").parentElement!;
  trigger.focus();
  await user.keyboard("{Enter}");
  expect(document.activeElement).toBe(screen.getByLabelText("Close menu"));
  expect(content.hasAttribute("inert")).toBe(true);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  expect(content.hasAttribute("inert")).toBe(false);
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
});

test("switching to desktop releases the mobile drawer's background lock", async () => {
  const { trigger, desktop } = workspace();
  await userEvent.click(trigger);
  desktop.matches = true;
  act(() => { desktop.dispatchEvent(new Event("change")); });
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(screen.getByRole("main").closest("[inert]")).toBeNull();
});

test("a late PDF cannot replace a newer template, and closing releases the preview", async () => {
  let resolveOld!: (response: Response) => void;
  const oldRequest = new Promise<Response>((resolve) => { resolveOld = resolve; });
  const fetchPdf = vi.fn()
    .mockReturnValueOnce(oldRequest)
    .mockResolvedValueOnce(new Response("classic"));
  vi.stubGlobal("fetch", fetchPdf);
  const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:classic");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  const view = render(<ResumePreviewModal versionId="sample" isOpen />);
  await userEvent.click(screen.getByRole("button", { name: "Classic ATS" }));
  expect(fetchPdf.mock.calls[0][1].signal.aborted).toBe(true);
  expect(fetchPdf.mock.calls[1][0]).toContain("template=classic");
  const frame = await screen.findByTitle("Resume PDF Preview");
  expect(frame.getAttribute("src")).toContain("blob:classic");
  await act(async () => { resolveOld(new Response("modern")); });
  expect(create).toHaveBeenCalledTimes(1);
  view.rerender(<ResumePreviewModal versionId="sample" isOpen={false} />);
  expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:classic");
});
