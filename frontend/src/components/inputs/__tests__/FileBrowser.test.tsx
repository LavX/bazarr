import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { expect, it } from "vitest";
import { FileBrowser } from "@/components/inputs/FileBrowser";
import { customRender, screen, waitFor } from "@/tests";
import server from "@/tests/mocks/node";

it("lists directories on the Sportarr side of a sports mapping", async () => {
  let browsedPath = "";
  server.use(
    http.get("/api/files/sportarr", ({ request }) => {
      browsedPath = new URL(request.url).searchParams.get("path") ?? "";
      return HttpResponse.json([
        { name: "sports", children: true, path: "/sports/" },
        { name: "soccer", children: true, path: "/soccer/" },
      ]);
    }),
  );
  customRender(<FileBrowser type="sportarr" />);
  await userEvent.click(screen.getByPlaceholderText("Click to start"));
  expect(await screen.findByText("/sports/")).toBeInTheDocument();
  expect(await screen.findByText("/soccer/")).toBeInTheDocument();
  // The initial listing is a plain empty-path browse: the backend seeds it
  // with the synced root folders for the default Sportarr instance.
  await waitFor(() => expect(browsedPath).toBe(""));
});

it("preserves manually typed folder paths without a trailing slash", async () => {
  const user = userEvent.setup();
  const changes: string[] = [];
  const browsed: string[] = [];
  server.use(
    http.get("/api/files/radarr", ({ request }) => {
      browsed.push(new URL(request.url).searchParams.get("path") ?? "");
      return HttpResponse.json([
        { name: "movies", children: true, path: "/movies/" },
      ]);
    }),
  );
  customRender(
    <FileBrowser
      type="radarr"
      onChange={(value) => {
        changes.push(value);
      }}
    />,
  );
  const input = screen.getByPlaceholderText("Click to start");
  await user.type(input, "/movies/2001 - A Space Odyssey (1968)");
  expect(input).toHaveValue("/movies/2001 - A Space Odyssey (1968)");
  expect(changes.at(-1)).toBe("/movies/2001 - A Space Odyssey (1968)");
  expect(browsed.at(-1)).toBe("/movies/");
});
