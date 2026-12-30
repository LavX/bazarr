/* eslint-disable camelcase */
import { expect, it } from "vitest";
import { customRender, screen } from "@/tests";
import { EgressProxyNotice } from "./index";

it("renders nothing when no egress proxy plugin is active", () => {
  customRender(<EgressProxyNotice />);
  expect(screen.queryByTestId("egress-proxy-active-notice")).toBeNull();

  customRender(
    <EgressProxyNotice
      egressProxy={{
        active: false,
        plugin_id: null,
        plugin_name: null,
        mode: "disabled",
        state: "disabled",
        kill_switch: true,
      }}
    />,
  );
  expect(screen.queryByTestId("egress-proxy-active-notice")).toBeNull();
});

it("renders a generic coordination notice naming the active egress proxy plugin", () => {
  customRender(
    <EgressProxyNotice
      egressProxy={{
        active: true,
        plugin_id: "sample_vpn",
        plugin_name: "Sample Tunnel Proxy",
        mode: "managed_service",
        state: "active",
        kill_switch: true,
      }}
    />,
  );
  const notice = screen.getByTestId("egress-proxy-active-notice");
  expect(notice).toHaveTextContent(
    "Outbound proxy routing is currently managed by Sample Tunnel Proxy.",
  );
  expect(notice).toHaveTextContent(
    "Manual proxy settings below are overridden while it is active.",
  );
});
