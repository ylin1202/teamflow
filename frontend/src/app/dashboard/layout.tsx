import Sidebar from "@/components/Sidebar";
import Header from "@/components/Header";
import OrgGate from "@/components/OrgGate";

export default function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <div className="flex min-h-screen bg-gray-50">
      <Sidebar />

      {/* Main content area */}
      <div className="flex-1 flex flex-col min-w-0">
        <Header />
        <main className="flex-1 p-6 max-w-7xl w-full mx-auto">
          <OrgGate>{children}</OrgGate>
        </main>
      </div>
    </div>
  );
}