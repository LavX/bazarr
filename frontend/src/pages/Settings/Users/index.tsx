import { FunctionComponent } from "react";
import { Container, Stack, Tabs, Title } from "@mantine/core";
import { useDocumentTitle } from "@mantine/hooks";
import { useAppTitle } from "@/apis/hooks/site";
import RolesPanel from "./RolesPanel";
import UsersPanel from "./UsersPanel";

const SettingsUsersView: FunctionComponent = () => {
  useDocumentTitle(`Users - ${useAppTitle()} (Settings)`);

  return (
    <Container fluid px="md" py="md">
      <Stack gap="md">
        <Title order={2}>Users & Roles</Title>
        <Tabs defaultValue="users">
          <Tabs.List mb="md">
            <Tabs.Tab value="users">Users</Tabs.Tab>
            <Tabs.Tab value="roles">Roles</Tabs.Tab>
          </Tabs.List>
          <Tabs.Panel value="users">
            <UsersPanel />
          </Tabs.Panel>
          <Tabs.Panel value="roles">
            <RolesPanel />
          </Tabs.Panel>
        </Tabs>
      </Stack>
    </Container>
  );
};

export default SettingsUsersView;
