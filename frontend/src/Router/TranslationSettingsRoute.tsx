import { FunctionComponent } from "react";
import { Navigate, useLocation } from "react-router";

export const TranslationRedirect: FunctionComponent = () => {
  const { search, hash } = useLocation();
  return <Navigate to={{ pathname: "/translation", search, hash }} replace />;
};

const TranslationSettingsRoute: FunctionComponent = () => {
  return <TranslationRedirect />;
};

export default TranslationSettingsRoute;
