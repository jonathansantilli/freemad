import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import App from "@/App";

const RUNS = [
  { file: "won.json", created: "2026-01-01T00:00:00", rounds: 1, winning_agents: ["alpha"] },
  { file: "undecided.json", created: "2026-01-02T00:00:00", rounds: 1, winning_agents: [] },
];

const transcript = (winning: string[]) => ({
  final_solution: "THE-FINAL-ANSWER",
  winning_agents: winning,
  scores: { ans1: 20 },
  transcript: [
    {
      round: 0,
      type: "generation",
      agents: {
        alpha: { response: { solution: "alpha says hi", answer_id: "ans1" } },
      },
    },
  ],
});

function stubFetch() {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const json = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200 });
    if (url.endsWith("/api/runs")) return json(RUNS);
    if (url.endsWith("/api/runs/won.json")) return json(transcript(["alpha"]));
    if (url.endsWith("/api/runs/undecided.json")) return json(transcript([]));
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Assembly: opening a past run", () => {
  it("shows the resolution view without a live run in this session", async () => {
    stubFetch();
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: /runs/i }));
    fireEvent.click(await screen.findByText("won.json"));
    await waitFor(() =>
      expect(document.body.textContent).toContain("Resolution View")
    );
  });

  it("says so when the run has no winning answer", async () => {
    stubFetch();
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: /runs/i }));
    fireEvent.click(await screen.findByText("undecided.json"));
    expect(
      await screen.findByText("Nothing to show for this run")
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("Resolution View");
  });
});
