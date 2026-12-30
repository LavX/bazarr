import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import queryClient from "@/apis/queries";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";
import { SESSION_QUERY_KEY } from "@/utilities/permissions";
import App from ".";

describe("App", () => {
  it("should render without crash", () => {
    queryClient.removeQueries({ queryKey: SESSION_QUERY_KEY });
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
