import java.util.List;

/**
 * Prints one line per app that has a start screen: its package, a tab, and its name as the launcher shows it.
 *
 * <p>Run as Android's shell user: {@code CLASSPATH=app-labels.dex app_process /system/bin AppLabels}.
 * Android's shell has no command that prints app names, so this asks the PackageManager through the system
 * context. Reflection only, so it builds against the plain JDK without android.jar.
 */
public final class AppLabels {
    public static void main(String[] args) throws Exception {
        Class.forName("android.os.Looper").getMethod("prepareMainLooper").invoke(null);
        Class<?> threadClass = Class.forName("android.app.ActivityThread");
        Object thread = threadClass.getMethod("systemMain").invoke(null);
        Object context = threadClass.getMethod("getSystemContext").invoke(thread);
        Object pm = context.getClass().getMethod("getPackageManager").invoke(context);

        Class<?> intentClass = Class.forName("android.content.Intent");
        Object intent = intentClass.getConstructor(String.class).newInstance("android.intent.action.MAIN");
        intentClass.getMethod("addCategory", String.class).invoke(intent, "android.intent.category.LAUNCHER");

        Class<?> pmClass = Class.forName("android.content.pm.PackageManager");
        Class<?> resolveClass = Class.forName("android.content.pm.ResolveInfo");
        List<?> found = (List<?>) pmClass.getMethod("queryIntentActivities", intentClass, int.class)
                .invoke(pm, intent, 0);
        StringBuilder out = new StringBuilder();
        for (Object info : found) {
            Object activity = resolveClass.getField("activityInfo").get(info);
            String pkg = (String) activity.getClass().getField("packageName").get(activity);
            Object label = resolveClass.getMethod("loadLabel", pmClass).invoke(info, pm);
            String name = String.valueOf(label).replaceAll("\\s+", " ").trim();
            out.append(pkg).append('\t').append(name.isEmpty() ? pkg : name).append('\n');
        }
        System.out.print(out);
        System.out.flush();
        System.exit(0); // systemMain leaves threads running; don't wait for them
    }
}
