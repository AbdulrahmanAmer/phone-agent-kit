import java.lang.reflect.Method;

/**
 * Turns XOS's Usf "hiber" freezer on or off through Usf's own binder interface.
 *
 * <p>Run as Android's shell user: {@code CLASSPATH=usf-hiber.dex app_process /system/bin UsfHiber on|off}.
 * Transaction 1 of ITranUsfAbility is enableHiber(boolean); checked on Usf 26.08.05.001. The interface
 * token makes Usf refuse the call if the interface ever changes. Reflection only, so it builds against
 * the plain JDK without android.jar.
 */
public final class UsfHiber {
    private static final String PKG = "com.transsion.usf";
    private static final String DESCRIPTOR = "com.transsion.hubsdk.tranusf.ITranUsfAbility";
    private static final int ENABLE_HIBER = 1;

    public static void main(String[] args) throws Exception {
        if (args.length != 1 || !(args[0].equals("on") || args[0].equals("off"))) {
            System.err.println("usage: UsfHiber on|off");
            System.exit(64);
        }
        Object binder = usfBinder();
        if (binder == null) {
            System.err.println("Usf's service isn't running");
            System.exit(69);
        }
        Class<?> parcel = Class.forName("android.os.Parcel");
        Method obtain = parcel.getMethod("obtain");
        Method recycle = parcel.getMethod("recycle");
        Object data = obtain.invoke(null);
        Object reply = obtain.invoke(null);
        try {
            parcel.getMethod("writeInterfaceToken", String.class).invoke(data, DESCRIPTOR);
            parcel.getMethod("writeInt", int.class).invoke(data, args[0].equals("on") ? 1 : 0);
            Class.forName("android.os.IBinder").getMethod("transact", int.class, parcel, parcel, int.class)
                    .invoke(binder, ENABLE_HIBER, data, reply, 0);
            parcel.getMethod("readException").invoke(reply);
        } finally {
            recycle.invoke(data);
            recycle.invoke(reply);
        }
        System.out.println("hiber " + args[0]);
    }

    /** Usf's bound service, as the shell user sees it, or null when it isn't running. */
    private static Object usfBinder() throws Exception {
        Class<?> intentClass = Class.forName("android.content.Intent");
        Class<?> componentClass = Class.forName("android.content.ComponentName");
        Object intent = intentClass.getConstructor(String.class).newInstance("com.transsion.BIND_USF_APP");
        Object component = componentClass.getConstructor(String.class, String.class)
                .newInstance(PKG, PKG + ".UsfMainService");
        intentClass.getMethod("setComponent", componentClass).invoke(intent, component);
        Object am = Class.forName("android.app.ActivityManager").getMethod("getService").invoke(null);
        return am.getClass().getMethod("peekService", intentClass, String.class, String.class)
                .invoke(am, intent, null, "com.android.shell");
    }
}
