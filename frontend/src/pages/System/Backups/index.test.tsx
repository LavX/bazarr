import { http, HttpResponse } from "msw";
import { customRender, screen } from "@/tests";
import server from "@/tests/mocks/node";
import SystemBackupsView from ".";

describe("System Backups", () => {
  it("should render with backups", async () => {
    server.use(
      http.get("/api/system/backups", () => {
        return HttpResponse.json({
          data: [],
        });
      }),
    );

    customRender(<SystemBackupsView />);

    expect(
      await screen.findByRole("button", { name: "Backup Now" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Name")).toBeInTheDocument();
    expect(screen.getByText("Size")).toBeInTheDocument();
    expect(screen.getByText("Time")).toBeInTheDocument();
  });
});
