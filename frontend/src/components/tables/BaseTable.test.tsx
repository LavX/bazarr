import {
  ColumnDef,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
} from "@tanstack/react-table";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import BaseTable from "@/components/tables/BaseTable";
import { customRender, screen, within } from "@/tests";

interface RowItem {
  id: number;
  name: string;
}

const columns: ColumnDef<RowItem>[] = [
  { header: "Name", accessorKey: "name" },
  { header: "ID", accessorKey: "id", enableSorting: false },
];

function SortableHarness({ data }: { data: RowItem[] }) {
  const table = useReactTable({
    data,
    columns,
    enableSorting: true,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });
  return <BaseTable instance={table} tableStyles={{ ariaLabel: "Items" }} />;
}

describe("BaseTable accessibility", () => {
  it("exposes a keyboard-scrollable region, col scopes, and sortable header buttons with aria-sort", async () => {
    const user = userEvent.setup();
    customRender(
      <SortableHarness
        data={[
          { id: 2, name: "Bravo" },
          { id: 1, name: "Alpha" },
        ]}
      />,
    );

    const region = screen.getByRole("region", { name: "Items" });
    expect(region).toHaveAttribute("tabindex", "0");

    const nameHeader = within(region).getByRole("columnheader", {
      name: /Name/,
    });
    const idHeader = within(region).getByRole("columnheader", { name: "ID" });
    expect(nameHeader).toHaveAttribute("scope", "col");
    expect(idHeader).toHaveAttribute("scope", "col");
    expect(nameHeader).toHaveAttribute("aria-sort", "none");
    expect(idHeader).not.toHaveAttribute("aria-sort");

    const sortButton = within(nameHeader).getByRole("button", {
      name: /Name/,
    });
    await user.click(sortButton);

    expect(nameHeader).toHaveAttribute("aria-sort", "ascending");
    expect(within(region).getByRole("status")).toHaveTextContent(
      "Sorted by Name, ascending",
    );

    await user.click(sortButton);
    expect(nameHeader).toHaveAttribute("aria-sort", "descending");
  });
});
