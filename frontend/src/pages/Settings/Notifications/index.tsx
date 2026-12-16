import { FunctionComponent } from "react";
import { Alert } from "@mantine/core";
import { Check, Layout, Message, Section } from "@/pages/Settings/components";
import { NotificationView } from "./components";

const SettingsNotificationsView: FunctionComponent = () => {
  return (
    <Layout name="Notifications">
      <Section header="Notifications">
        <NotificationView></NotificationView>
      </Section>
      <Section header="Options">
        <Check
          label="Silent for Manual Actions"
          settingKey="settings-general-dont_notify_manual_actions"
        ></Check>
        <Message>
          Suppress notifications when manually download/upload subtitles.
        </Message>
        <Check
          label="Notify when a library sync finds no missing subtitles"
          settingKey="settings-general-notify_if_nothing_is_missing_for_signalr_event"
        ></Check>
        <Message>
          Send a notification when Sonarr, Radarr or Sportarr triggers a sync
          for an item or league that is already fully subtitled. Off by default.
        </Message>
        <Check
          label="Enhanced notifications"
          settingKey="settings-general-enhanced_notifications"
        ></Check>
        <Message>
          Format notifications like Radarr and Sonarr with an event title,
          language, provider, score and metadata links when available. Form, XML
          and JSON providers keep the legacy payload.
        </Message>
        <Alert color="yellow" variant="light" mt="xs">
          This changes the title and content of your notifications. Third-party
          software that parses Bazarr notifications (such as Notifiarr) may stop
          working. Disabled by default.
        </Alert>
      </Section>
    </Layout>
  );
};

export default SettingsNotificationsView;
