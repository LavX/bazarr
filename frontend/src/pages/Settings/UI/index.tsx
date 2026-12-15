import { FunctionComponent } from "react";
import {
  Check,
  Layout,
  Message,
  Section,
  Selector,
} from "@/pages/Settings/components";
import { uiPageSizeKey } from "@/utilities/storage";
import { colorSchemeOptions, pageSizeOptions } from "./options";

const SettingsUIView: FunctionComponent = () => {
  return (
    <Layout name="Interface">
      <Section header="List View">
        <Selector
          label="Page Size"
          options={pageSizeOptions}
          settingKey={uiPageSizeKey}
          defaultValue={50}
        ></Selector>
      </Section>
      <Section header="Style">
        <Selector
          label="Theme"
          options={colorSchemeOptions}
          settingKey="settings-general-theme"
          defaultValue={"auto"}
        ></Selector>
      </Section>
      <Section header="Badge Display">
        <Check
          label="Show Live Badge"
          settingKey="settings-general-show_live_badge"
        ></Check>
        <Message>
          Controls whether the "LIVE" badge appears while Bazarr is connected to
          Sonarr or Radarr. Turn this off if you prefer a cleaner interface. The
          "DOWN" badge (connection lost) and the "OFF" badge (real-time updates
          disabled) are always shown so the two states stay distinguishable.
          This option affects badge visibility only, not the actual connection
          status.
        </Message>
      </Section>
    </Layout>
  );
};

export default SettingsUIView;
