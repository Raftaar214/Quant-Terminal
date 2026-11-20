// Sell a 20 delta strangle at 09:30 and close it at 15:00.
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;

public class Strategy {
    private static final BufferedReader IN = new BufferedReader(new InputStreamReader(System.in));

    private static void send(String text) {
        System.out.println(text);
        System.out.flush();
    }

    private static String askStrike(String kind) throws IOException {
        send("STRIKE delta 20 " + kind);
        return IN.readLine().trim().split("\\s+")[1];
    }

    public static void main(String[] args) throws IOException {
        String line;
        while ((line = IN.readLine()) != null) {
            String[] parts = line.trim().split("\\s+");
            if (parts[0].equals("STOP")) break;
            if (!parts[0].equals("BAR")) continue;
            if (parts[1].equals("09:30")) {
                String call = askStrike("CE"), put = askStrike("PE");
                if (!call.equals("-1") && !put.equals("-1")) {
                    send("SELL CE " + call + " 1");
                    send("SELL PE " + put + " 1");
                    send("ENTER 2.0");
                    IN.readLine();
                }
            }
            if (parts[1].equals("15:00")) send("EXIT");
            send("NEXT");
        }
    }
}
