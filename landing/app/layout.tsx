import './globals.css';
import type { Metadata } from 'next';
export const metadata: Metadata = { title: 'Crumenae — Le tue crypto, sotto il tuo controllo', description: 'Wallet multichain e dati fiscali, sul tuo computer.' };
export default function Layout({children}:{children:React.ReactNode}) { return <html lang="it"><body>{children}</body></html> }
