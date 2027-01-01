import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";
import App from ".";

describe("App", () => {
  it("should render without crash", () => {
    server.use(
      http.get("/api/system/searches", () => {
        return HttpResponse.json([]);
      }),
    );

    server.use(
      http.get("/api/system/jobs", () => {
        return HttpResponse.json({});
      }),
    );

    delete (window as Partial<Window>).Bazarr;

    customRender(<App />);

    expect(screen.getByText("Bazarr+ is starting up")).toBeInTheDocument();
  });
});
